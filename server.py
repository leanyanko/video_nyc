"""One Minute: turns a storyboard into a single joined video.

Runs on your own computer at http://127.0.0.1:8632. Python 3.9+ and ffmpeg.
Subtitles and cover pictures (finish.py) also need the packages in
requirements.txt, which start.command installs.
"""
import array
import base64
import functools
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import finish
import instagram
import scenario
import youtube
from finish import Problem

HERE = Path(__file__).resolve().parent
DATA = Path(os.environ.get("ONE_MINUTE_DATA", HERE / "data"))
MEDIA = DATA / "media"
STATE_FILE = DATA / "state.json"
PORT = int(os.environ.get("PORT", "8632"))
TESTING = "TEST_SERVICE" in os.environ  # points both services at a local stand-in
KLING = os.environ.get("TEST_SERVICE", "https://api-singapore.klingai.com")
FAL = os.environ.get("TEST_SERVICE", "https://queue.fal.run")

# Both services run Kling 4.5 Preview. The other video MODELS run at fal.ai only.
# Prices are dollars from each service's own pages, December 2026. Video is per second.
SERVICES = {
    "kling": {"name": "Kling", "prices": {"draft": 0.066, "final": 0.246, "character": 0.063, "outfit": 0.066}},
    "fal": {"name": "fal.ai", "prices": {"draft": 0.066, "final": 0.246, "character": 0.02, "outfit": 0.063}},
}
# The video models. "draft" is the price for a second at "size". "name" in the prompt is how the model wants its pictures called.
# Only Kling turns a draft into the same film in 1080p. The others film at a fixed size. "open" = anybody can download the model.
# "still" = the model takes no pictures of people and places, only the picture that the film begins with. The app makes that one first,
# for the price "first".
MODELS = {
    "kling": {"title": "Kling 4.5", "shortest": 3, "longest": 45, "draft": 0.066, "size": "480p", "sharp": True, "picture": "@image_%s"},
    "happywan": {"title": "HappyWan", "id": "alibaba/happy-wan/reference-to-video", "shortest": 2, "longest": 45, "draft": 0.10, "size": "720p",
                 "half": 1799884800000, "picture": "Image %s"},  # half price until then (January 14, 2027, UTC), says fal.ai
    "h3": {"title": "MiniMax H3", "open": True, "id": "minimax/h3/reference-to-video", "shortest": 5, "longest": 15, "draft": 0.06, "size": "768p",
           "free": 5, "extra": 0.08, "picture": "Image %s"},  # pictures after the fifth cost extra
    "ltx": {"title": "LTX-2.5", "open": True, "id": "lightricks/ltx-2.5/image-to-video/fast", "shortest": 6, "longest": 20, "step": 2, "draft": 0.09,
            "size": "720p", "still": True, "first": 0.063, "picture": "image %s"},
    "wan": {"title": "Wan 3.0", "id": "alibaba/wan-3.0/reference-to-video", "shortest": 2, "longest": 30, "draft": 0.10, "size": "720p",
            "picture": "Image %s"},
    "seedance": {"title": "Seedance 2.5", "id": "bytedance/seedance-2.5/reference-to-video", "shortest": 4, "longest": 30, "draft": 0.2205,
                 "size": "480p", "picture": "@Image%s"},
}
# Every API the app is connected to, for the "API settings" window. A key is stored in data/key-<id>.
# A new video service also needs its own part in submit() and check().
APIS = {
    "fal": {"name": "fal.ai", "url": "https://fal.ai/dashboard/keys",
            "about": "Films with every video model and makes character pictures."},
    "kling": {"name": "Kling, direct", "url": "https://kling.ai/dev/api-key",
              "about": "Films with the same model, billed by Kling. It opens 4.5 Preview to selected developers only, and "
                       "does not refund balance, so check that your account has it before you add money."},
    "anthropic": {"name": "Anthropic (Claude)", "url": "https://platform.claude.com/settings/keys",
                  "about": "Suggests cover texts, writes the texts for your posts and splits scenarios that have no headings. Optional."},
}
PICTURE_MODEL = "fal-ai/flux-2"  # these four are fal.ai's names; Kling's are in submit()
OUTFIT_MODEL = "google/nano-banana-2.1/edit"  # changes the clothes in a picture and keeps the person
DRAFT_MODEL = "kling/v4.5-preview/reference-to-video"
FINAL_MODEL = "kling/v4.5-preview/draft-to-video"
MOST_PICTURES = 9  # reference pictures the model accepts for one take
LONGEST_TAKE = 45  # seconds the longest model can make in one go; see longest()
SHAPES = {"9:16": (9, 16), "16:9": (16, 9)}

lock = threading.RLock()
pool = ThreadPoolExecutor(max_workers=32)  # these mostly wait for the video service
drawing = threading.Lock()  # one cover at a time
cutting = threading.Lock()  # one start at a time
encoding = threading.Semaphore(2)  # but only two ffmpeg jobs at a time


# ---------- state ----------

def load_state():
    """state = {"service": ..., "projects": [{"id", "rev", "project", "assets"}, ...]}
    A project's "rev" goes up with every edit, so that two open tabs can't undo each other."""
    if not STATE_FILE.exists():
        project = json.loads((HERE / "example.json").read_text("utf-8"))
        return {"projects": [{"id": "first", "rev": 1, "project": project, "assets": {}}]}
    saved = json.loads(STATE_FILE.read_text("utf-8"))
    if "projects" not in saved:
        # Before December 28, 2026 the app held a single project. Keep its file as a backup.
        backup = DATA / "state-before-projects.json"
        if not backup.exists():
            shutil.copy2(STATE_FILE, backup)
        saved = {"service": saved.get("service"), "projects": [
            {"id": "first", "rev": 1, "project": saved["project"], "assets": saved["assets"]}]}
    return saved


def cuts_from_scenes(pr):
    """For a short time, flashbacks and existing film were settings of the scenes: "clip" (shown instead of filming), "over" (shown over
    the talk of a scene) and "with" (filmed in one take with an earlier scene). Now all of that is pr["edit"], the list of pieces that
    the film is cut from; see timeline(). What was filmed stays as it is."""
    scenes = pr["project"]["scenes"]
    if not any(s.get("clip") or s.get("over") or s.get("with") for s in scenes):
        return
    backup = DATA / "state-before-cuts.json"
    if not backup.exists():
        shutil.copy2(STATE_FILE, backup)
    clips, overs, group = {s["id"]: s["clip"] for s in scenes if s.get("clip")}, {s["id"]: s["over"] for s in scenes if s.get("over")}, {}
    seen = set()
    for s in scenes:
        if s["id"] in clips or s["id"] in overs:
            continue
        if s.get("with") in seen:
            group[s["id"]] = group.get(s["with"], s["with"])
        seen.add(s["id"])
    pr["with"], pr["apart"] = group, list(overs)
    recap = (pr.get("opening") or {}).pop("recap", None)
    pr["project"] = clean_project(dict(pr["project"], scenes=[s for s in scenes if s["id"] not in clips]))
    pr["project"]["length"] = sum(s["seconds"] for s in pr["project"]["scenes"])
    settle(pr)
    made, rows = scene_pieces(pr), []
    for s in scenes:
        c = clips.get(s["id"])
        if c:
            a = pr["assets"].pop("draft:" + s["id"], {})
            if a.get("file"):  # only a copy of film that is there
                (MEDIA / a["file"]).unlink(missing_ok=True)
            row = {"file": raw_of(c["file"])[0], "start": c["start"] + raw_of(c["file"])[1], "seconds": s["seconds"], "name": c.get("from") or s["title"], "take": ""}
            if s["id"] == recap:
                pr["recap"] = row
            else:
                rows.append(row)
            continue
        x = made[s["id"]]
        a = pr["assets"].get("draft:" + x["take"]["id"], {})
        row = {"file": a.get("file"), "take": x["take"]["id"], "start": x["from"], "seconds": x["to"] - x["from"], "name": s["title"]}
        if s["id"] in overs:
            o = overs[s["id"]]
            raw, skipped = raw_of(o["file"])
            row["over"] = {"file": raw, "start": o["start"] + skipped, "seconds": o["seconds"], "at": o["at"], "name": o.get("from") or ""}
        last = rows[-1] if rows else {}
        if row["file"] and last.get("file") == row["file"] and not last.get("over") and abs(last["start"] + last["seconds"] - row["start"]) < 0.01:
            last["seconds"], last["name"] = last["seconds"] + row["seconds"], last["name"] + ", " + row["name"]
        else:
            rows.append(row)
    if overs or len([c for c in clips if c != recap]):
        pr["edit"] = clean_edit(rows)
    for t in takes(pr):
        a = pr["assets"].get("draft:" + t["id"], {})
        if a.get("file") and a.get("scenes") == [s["id"] for s in t["scenes"]]:
            a["accepted"] = signature(pr, "draft:" + t["id"])


def add_waiting_videos():
    """Adds each file in the "add-videos" folder as a new video, once. A file holds
    {"project": {...}, "character_from": id of the video whose picture it uses, "cover": {...},
    "people": other people in it}. With "for" instead of "project" it gives an existing video its first cover text or an "edit"."""
    for f in sorted((HERE / "add-videos").glob("*.json")):
        item = json.loads(f.read_text("utf-8"))
        if "for" in item:
            for pr in state["projects"]:
                if pr["id"] == item["for"] and "cover" in item and "cover" not in pr:
                    pr["cover"] = clean_cover(item["cover"])
                if pr["id"] == item["for"] and "edit" in item:  # a cut of the film that was made for the person
                    try:
                        change_edit(pr, item["edit"])
                    except Problem as e:
                        print(e)
            keep_script(f)
            continue
        source = next((pr for pr in state["projects"] if pr["id"] == item.get("character_from")), None)
        pr = new_project(source)
        set_project(pr, item["project"])
        if "cover" in item:
            pr["cover"] = clean_cover(item["cover"])
        for person in item.get("people", []):  # [{"name", "about"}], unless somebody has that name already
            if person["name"].lower() not in [a["name"].lower() for a in shelf(pr).values()]:
                add_to_library(pr, "person", person["name"], person["about"])
        keep_script(f)
        print("Added the video “%s”." % pr["project"]["title"])


def keep_script(f):
    save_state()
    kept = HERE / "saved-scripts"
    kept.mkdir(exist_ok=True)
    f.replace(kept / f.name)


def find_project(pid):
    for pr in state["projects"]:
        if pr["id"] == pid:
            return pr
    raise Problem("The app was updated or this video is gone. Reload the page.")


def in_list():
    return [x for x in state["projects"] if not x.get("removed")]


def remove_project(pr, away):
    """Takes a video out of the list, or puts it back. Nothing is deleted: its films stay on the disk, other videos keep the clips and
    the last picture they took from it, and people and places belong to the series anyway. Returns the video to show if this one was open."""
    if not away:
        pr.pop("removed", None)
        return pr
    title = pr["project"]["title"] or "Untitled"
    if any(a.get("status") == "working" for a in pr["assets"].values()):
        raise Problem("“%s” is being made right now. Remove it when that is done." % title)
    if any((pr.get(where, {}).get("job") or {}).get("status") == "working" for where in PLACES_TO_PUBLISH):
        raise Problem("“%s” is being posted right now. Remove it when that is done." % title)
    row = [x for x in in_list() if x["series"] == pr["series"]]
    others = [x for x in row if x is not pr]
    if not others:
        raise Problem("This is the only video of the series. Make another one first.")
    pr["removed"] = int(time.time())
    return others[min(row.index(pr), len(others) - 1)] if pr in row else others[0]


PLACES_TO_PUBLISH = ("instagram", "youtube")


def new_project(source=None, copy=True, series=None):
    """An empty video, one that copies another, or (copy=False) the next video of the same series:
    without scenes, but with the main character, the look and the shape of the video it comes after."""
    project, assets = {"title": "Untitled video", "scenes": [{"title": "Scene 1", "seconds": 8}]}, {}
    if source:
        if copy:
            project = json.loads(json.dumps(source["project"]))
            project["title"] = (project["title"] + " (copy)")[:120]
        else:
            project.update({k: source["project"][k] for k in ("character", "look", "aspect", "model") if k in source["project"]})
        hero = source["assets"].get("character", {})
        keep = {k: v for k, v in hero.items() if k in ("file", "own", "mode", "made_from")}
        assets = {"character": dict(keep, status="ready", error=None)} if hero.get("file") else {}
    pr = {"id": os.urandom(4).hex(), "rev": 1, "project": clean_project(project), "assets": assets,
          "series": source["series"] if source else series or state["series"][0]["id"]}
    if source:
        pr.update({k: json.loads(json.dumps(source[k])) for k in ("lead", "lead_names", "lead_text") if k in source})
        if copy:
            pr.update({k: json.loads(json.dumps(source[k])) for k in ("cover", "found", "not_people", "ending", "outfits", "opening", "recap", "direct") if k in source})
    settle(pr)
    state["projects"].append(pr)
    return pr


def set_project(pr, project):
    before, own, split, known, pr["project"] = model_of(pr), own_models(pr), pr["project"]["split"], {s["id"] for s in pr["project"]["scenes"]}, clean_project(project)
    if pr["project"]["split"] != split:
        pr.pop("by_hand", None)
    if model_of(pr) != before:  # each model has its own parts, and what it filmed comes back with it
        kept = pr.setdefault("model_starts", {})
        kept[before] = pr["starts"]
        pr["starts"] = kept.get(model_of(pr), pr["starts"])
        settle(pr)
        recall(pr)
    else:
        settle(pr)
        if own_models(pr) != own:
            recall(pr)
    if pr.get("edit") is not None:  # new scenes are in the film at once, after the scene before them in the script
        place_new(pr, [s["id"] for s in pr["project"]["scenes"] if s["id"] not in known])
    number_post(pr)
    pr["rev"] += 1


def place_new(pr, new):
    ids, where = [s["id"] for s in pr["project"]["scenes"]], scene_pieces(pr)
    for sid in new:
        rows, earlier = pr["edit"], ids[:ids.index(sid)]
        at, p = 0, where[sid]
        for n, x in enumerate(rows, 1):
            if any(y in earlier and min(q, x["start"] + x["seconds"]) - max(b, x["start"]) > 0.3 for y, b, q in spans_of(pr, x)):
                at = n
        row = clean_edit([{"take": p["take"]["id"], "start": p["from"], "seconds": p["to"] - p["from"], "name": next(s["title"] for s in pr["project"]["scenes"] if s["id"] == sid)}])[0]
        pr["edit"] = rows[:at] + [row] + rows[at:]
        pr["shows"] = dict(pr.get("shows") or {}, **{row["id"]: {"file": None, "scenes": [[sid, p["from"], p["to"]]]}})


def back_up():
    """Keeps the scripts and settings as they were before the first change of a day, for two weeks. The videos are not part of it."""
    folder = DATA / "backups"
    copy = folder / time.strftime("state-%Y-%m-%d.json")
    if copy.exists() or not STATE_FILE.exists():
        return
    try:
        folder.mkdir(exist_ok=True)
        shutil.copyfile(STATE_FILE, copy.with_suffix(".tmp"))
        copy.with_suffix(".tmp").replace(copy)
        for old in sorted(folder.glob("state-*.json"))[:-14]:
            old.unlink()
    except OSError as e:  # the change itself matters more
        print("No backup was made: %s" % e)


def save_state():
    back_up()
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), "utf-8")
    tmp.replace(STATE_FILE)


def key_file(service):
    return DATA / ("key-" + service)


def read_key(service):
    f = key_file(service)
    return f.read_text().strip() if f.exists() else ""


def service():
    return state.get("service") if state.get("service") in SERVICES else "kling"


def mode():
    return "real" if read_key(service()) else "practice"


def table(value):
    return value if isinstance(value, dict) else {}


WHO = r"lead|person:[a-z0-9]+"


def clean_edit(rows):
    """The pieces of a film: [{"id", "file", "take", "start", "seconds", "name", "over"}]. "file" is a filmed file as it came, before its
    opening was cut, and the times are seconds of it. It is None for a take that is not filmed yet. "over" is film that is seen, without its
    sound, while the piece goes on: {"file", "start", "seconds", "name", "at": seconds after the start of the piece}. "pick" marks a scene
    for which the person chose an older version of its take; see choose_for_scene()."""
    def piece(x, least):
        return {"file": x["file"] if x.get("file") and re.fullmatch(r"[\w-]+\.mp4", str(x["file"])) else None, "start": number(x.get("start"), 0, 3600, 3),
                "seconds": number(x.get("seconds"), least, 300, 3), "name": str(x.get("name") or "")[:200]}
    out, seen = [], set()
    for x in list(rows)[:100]:
        row = dict(piece(x, 0.3), id=str(x.get("id") or "")[:12], take=str(x.get("take") or "")[:16])
        if not re.fullmatch(r"[a-z0-9]+", row["id"]) or row["id"] in seen:
            row["id"] = os.urandom(4).hex()
        seen.add(row["id"])
        if not row["file"] and not row["take"]:
            continue
        if isinstance(x.get("over"), dict) and x["over"].get("file"):
            row["over"] = dict(piece(x["over"], 0.3), at=number(x["over"].get("at"), 0, max(0, row["seconds"] - 0.3), 3))
        if x.get("pick"):
            row["pick"] = True
        out.append(row)
    return out


def clean_project(p):
    def text(value, limit):
        return str(value or "")[:limit]
    scenes, seen = [], set()
    for s in list(p.get("scenes") or [])[:30]:
        sid = re.sub(r"[^a-z0-9]", "", str(s.get("id", "")).lower())[:12]
        if not sid or sid in seen:
            sid = os.urandom(4).hex()
        seen.add(sid)
        try:
            seconds = int(s.get("seconds", 8))
        except (TypeError, ValueError):
            seconds = 8
        scenes.append({
            "id": sid, "title": text(s.get("title"), 120),
            "prompt": text(s.get("prompt"), 3000),
            "seconds": max(3, min(LONGEST_TAKE, seconds)),
            "cut": bool(s.get("cut")),
            "model": s.get("model") if s.get("model") in MODELS else "",  # "" = the one of the whole video; see take_model()
            # A place from the library, "" for none, or "auto" to find it by the scene's title.
            "place": s["place"] if re.fullmatch(r"auto|place:[a-z0-9]+", str(s.get("place"))) else "",
            # Things that the person switched on or off here. The others are found by the text; see cast().
            "things": {k: bool(v) for k, v in list(table(s.get("things")).items())[:50] if re.fullmatch(r"thing:[a-z0-9]+", k)},
            # The same for people: {"lead" or "person:<id>": is in this scene}. The main character is, unless switched off.
            "people": {k: bool(v) for k, v in list(table(s.get("people")).items())[:50] if re.fullmatch(WHO, k)},
            # Who wears something else here than in the rest of the video: {the same keys: outfit, or "avatar" for its clothes}
            "wears": {k: v for k, v in list(table(s.get("wears")).items())[:50]
                      if re.fullmatch(WHO, k) and re.fullmatch(r"avatar|outfit:[a-z0-9]+", str(v))},
        })
    try:
        length = int(p["length"])
    except (KeyError, TypeError, ValueError):
        length = sum(s["seconds"] for s in scenes) if len(scenes) > 1 else LONGEST_TAKE
    return {
        "title": text(p.get("title"), 120), "look": text(p.get("look"), 1500),
        "character": text(p.get("character"), 1500), "caption": text(p.get("caption"), 120),
        "aspect": p.get("aspect") if p.get("aspect") in ("9:16", "16:9") else "9:16",
        # What people wear in this video, if not the clothes in their picture: {"lead" or "person:<id>": text}
        "clothes": {k: text(v, 400) for k, v in list(table(p.get("clothes")).items())[:50]
                    if re.fullmatch(WHO, k) and str(v).strip()},
        "model": p.get("model") if p.get("model") in MODELS else "kling",
        "scenes": scenes, "length": max(5, min(300, length)),
        "split": p.get("split") if p.get("split") in ("auto", "manual") else "manual" if any(s["cut"] for s in scenes) else "auto",
    }


def model_of(pr):
    return pr["project"].get("model", "kling")


def own_models(pr):
    return {s["id"]: s["model"] for s in pr["project"]["scenes"] if s.get("model")}


def take_model(pr, t):
    """Who films a take. A scene can have a model of its own. That one films it when the scene is a take by itself, and otherwise only
    in its own extra take; see solo()."""
    return len(t["scenes"]) == 1 and t["scenes"][0].get("model") or model_of(pr)


# One scene of a take can also be filmed once more by itself, for example with another model. The take stays as it is. The extra take has
# the name "solo" + the scene's id. It is not in takes(), and the film shows it in place of that scene; see place_solo().

def solo(tid):
    """The scene of an extra take, or None for an ordinary take."""
    return tid[4:] if tid.startswith("solo") else None


def longest(pr):
    """Seconds that the model of this video can film in one go."""
    return MODELS[model_of(pr)]["longest"]


def number(value, low, high, digits=2):
    try:
        return round(max(low, min(high, float(value))), digits)
    except (TypeError, ValueError):
        return low


def clean_cover(c):
    return {"text": str(c.get("text") or "")[:120], "at": number(c.get("at"), 0, 3600),
            "place": "top" if c.get("place") == "top" else "bottom"}


def clean_lines(lines):
    """Subtitles: [{"start", "end", "text"}], in order and never two at once."""
    out = []
    for x in list(lines)[:500]:
        start = number(x.get("start"), 0, 3600)
        out.append({"start": start, "end": max(start + 0.2, number(x.get("end"), 0, 3600)),
                    "text": str(x.get("text") or "")[:200]})
    out.sort(key=lambda x: x["start"])
    for a, b in zip(out, out[1:]):
        a["end"] = min(a["end"], b["start"])
    return out


def roots(pr):
    """{scene id: the scene it is filmed with}, for the scenes that share a take with an earlier scene although others are shown between
    them; see group_rooms()."""
    out, before = {}, set()
    for s in pr["project"]["scenes"]:
        if s["id"] in pr.get("apart", []):
            continue
        root = pr.get("with", {}).get(s["id"])
        if root in before and root not in out:
            out[s["id"]] = root
        before.add(s["id"])
    return out


# Kinds of places that a scene can name. Two scenes that name different ones are not in the same place.
SPOTS = {name: re.compile(r"\b(?:%s)\b" % words, re.I) for name, words in {
    "kitchen": "kitchen", "bedroom": "bedroom|bedside", "living room": "living ?room|sofa|couch", "bathroom": "bathroom|shower", "hall": "hallway|corridor|staircase|stairwell",
    "bar": "bar|pub|cocktail bar", "cafe": "caf[eé]|coffee ?(?:shop|house)|diner", "restaurant": "restaurant", "office": "office|meeting room|conference room",
    "shop": "shop|store|boutique|supermarket", "hotel": "hotel|lobby", "gym": "gym", "hospital": "hospital|clinic", "car": "car|taxi|cab", "subway": "subway|metro|train",
    "park": "park", "street": "street|sidewalk|avenue|crosswalk", "garden": "garden|backyard", "beach": "beach", "roof": "rooftop"}.items()}
OUTSIDE = {"park", "street", "garden", "beach", "roof"}


def spots(pr, s):
    """The kinds of places that a scene names, outside of what people say."""
    place = library()["assets"].get(cast(pr)[s["id"]]["place"], {}).get("name") or ""
    words = re.sub(r'["“][^"”]*["”]', " ", "\n".join([place, s["title"], s["prompt"]]))
    return {name for name, r in SPOTS.items() if r.search(words)}


def elsewhere(pr, a, b):
    """Whether two scenes are surely in different places."""
    linked = cast(pr)
    one, two = linked[a["id"]]["place"], linked[b["id"]]["place"]
    if one and two:
        return one != two
    first, second = spots(pr, a), spots(pr, b)
    return bool(first and second) and not first & second


def told_place(pr, t, n):
    """Where shot n of a take is, in words that tie it to an earlier shot, for a scene without a place from the library."""
    s, before = t["scenes"][n - 1], t["scenes"][:n - 1]
    same = next((i for i, x in enumerate(before, 1) if not elsewhere(pr, x, s)), None)
    if not same:
        return ", in another place than the shots before it"
    return ", in the same place as Shot %d%s" % (same, ", outdoors" if (spots(pr, s) or spots(pr, before[same - 1])) <= OUTSIDE and (spots(pr, s) | spots(pr, before[same - 1])) else "")


def is_flashback(scene):
    """The title says so. A flashback is another time and place, so it never shares a take with the scenes around it."""
    return bool(re.search(r"\b(flash-?\s?backs?|memory|memories)\b", scene["title"], re.I)) and not re.search(r"\b(back (at|to|on|in|from)|after)\b", scene["title"], re.I)


def keep_groups(pr):
    """The person chose what is filmed together. After scenes were moved or deleted, every group is named after its first scene again."""
    groups, ids = {}, [s["id"] for s in pr["project"]["scenes"]]
    for sid in ids:
        groups.setdefault(pr.get("with", {}).get(sid, sid), []).append(sid)
    pr["with"] = {sid: g[0] for g in groups.values() for sid in g[1:]}
    pr["apart"] = [sid for sid in ids if sid in pr.get("apart", []) and groups.get(sid) == [sid]]


def why_not(pr, t, s):
    """What speaks against filming a scene in this take: "", "too long" or "other clothes"."""
    if sum(x["seconds"] for x in t["scenes"]) + s["seconds"] > longest(pr):
        return "too long"
    return "other clothes" if clash(pr, t, s) else ""


def clash(pr, t, s):
    """Who wears other clothes in this scene than in the take."""
    linked = cast(pr)
    return [who for who in linked[s["id"]]["present"] if any(who in linked[x["id"]]["present"] and look(pr, who, x) != look(pr, who, s) for x in t["scenes"])]


def film_together(pr, sid, tid):
    """Moves a scene into a take, or into one of its own (tid ""). The film keeps showing what is there until the take is filmed."""
    scenes, before = {s["id"]: s for s in pr["project"]["scenes"]}, takes(pr)
    target = next((t for t in before if t["id"] == tid), None)
    if sid not in scenes or (tid and not target):
        raise Problem("This scene is not there any more.")
    if target and sid in [s["id"] for s in target["scenes"]]:
        return
    if target and why_not(pr, target, scenes[sid]):
        raise Problem({"too long": "Together these scenes are longer than %s films in one take." % MODELS[model_of(pr)]["title"],
                       "other clothes": "Somebody wears other clothes in this scene."}[why_not(pr, target, scenes[sid])])
    if any(pr["assets"].get(kind + t["id"], {}).get("status") == "working" for t in before for kind in ("draft:", "final:")):
        raise Problem("Something is being filmed. Wait until it is ready.")
    valid = {t["id"]: [s["id"] for s in t["scenes"]] for t in before for a in [pr["assets"].get("draft:" + t["id"], {})]
             if a.get("file") and signature(pr, "draft:" + t["id"]) in (a.get("made_from"), a.get("accepted"))}
    remember_scenes(pr)
    order, groups = list(scenes), [[s["id"] for s in t["scenes"] if s["id"] != sid] + ([sid] if t is target else []) for t in before] + ([] if target else [[sid]])
    groups = [sorted(g, key=order.index) for g in groups if g]
    pr["with"], pr["apart"] = {x: g[0] for g in groups for x in g[1:]}, [g[0] for g in groups if len(g) == 1]
    pr["by_hand"], pr["grouped"], pr["starts"] = True, True, [g[0] for g in groups]
    settle(pr)
    for t in takes(pr):  # the same scenes as before are still the same take
        if valid.get(t["id"]) == [s["id"] for s in t["scenes"]]:
            pr["assets"]["draft:" + t["id"]]["accepted"] = signature(pr, "draft:" + t["id"])


def remember_scenes(pr):
    """Before the takes change: which scene is where in the pieces of the film."""
    if pr.get("edit") is None:
        pr["edit"] = clean_edit([x for x in timeline(pr) if not x.get("recap")])
    pr["shows"] = {x["id"]: {"file": x["file"], "scenes": spans_of(pr, x)} for x in pr["edit"]}


def replan(pr):
    """Pieces of the film that are not filmed yet follow the takes: each of their scenes is shown in the take it will be filmed in."""
    rows, shows = pr.get("edit"), pr.get("shows") or {}
    if rows is None and any(not x["file"] for x in shows.values()):  # left from a cut that is not there any more
        pr["shows"] = {k: x for k, x in shows.items() if x["file"]}
    if rows is None or all(x["file"] for x in rows):
        return
    if not any(x["file"] or x.get("over") for x in rows):  # nothing is filmed, so there is nothing to keep
        pr["edit"] = None
        pr.pop("shows", None)
        return
    where, out, done = scene_pieces(pr), [], set()
    for x in rows:
        inside = [] if x["file"] else [sid for sid, p, q in sorted(spans_of(pr, x), key=lambda y: y[1]) if sid in where and sid not in done
                                       and min(q, x["start"] + x["seconds"]) - max(p, x["start"]) > 0.3]
        if not inside:
            if x["file"] or x["take"] in {p["take"]["id"] for p in where.values()}:
                out.append((x, shows.get(x["id"])))
            continue
        new = []
        for sid in inside:
            done.add(sid)
            p, tid = where[sid], where[sid]["take"]["id"]
            start, end, title = p["from"], p["to"], next(s["title"] for s in pr["project"]["scenes"] if s["id"] == sid)
            last = new[-1] if new else None
            if last and last["take"] == tid and abs(last["start"] + last["seconds"] - start) < 0.05:
                last["seconds"], last["name"] = end - last["start"], last["name"] + ", " + title
                last["inside"].append([sid, start, end])
            else:
                new.append({"id": x["id"] if not new else os.urandom(4).hex(), "file": None, "take": tid, "start": start, "seconds": end - start, "name": title, "inside": [[sid, start, end]]})
        over, at = x.get("over"), 0
        for y in new:
            if over and (at <= over["at"] < at + y["seconds"] or y is new[-1]):
                y["over"], over = dict(over, at=max(0, over["at"] - at)), None
            at += y["seconds"]
            out.append((y, {"file": None, "scenes": y.pop("inside")}))
    pr["edit"] = clean_edit(x for x, _ in out)
    pr["shows"] = {x["id"]: kept for x, kept in out if kept}


def take_over(pr, tid):
    """A take with other scenes than before was filmed. Its scenes take the places that they have in the film. Returns whether that was so."""
    times, rows, out, done = scene_times(pr, tid), pr.get("edit"), [], set()
    a, shows, old = pr["assets"]["draft:" + tid], {}, pr["shows"]
    if rows is None or not any(x["take"] and x["id"] in old and old[x["id"]]["file"] == x["file"] for x in rows):
        return False

    def piece(sid):
        done.add(sid)
        return {"file": a["file"], "take": tid, "start": times[sid][0], "seconds": times[sid][1] - times[sid][0],
                "name": next(s["title"] for s in pr["project"]["scenes"] if s["id"] == sid)}
    for x in rows:
        shows[x["id"]] = spans_of(pr, x)
        spans = [(sid, max(p, x["start"]), min(q, x["start"] + x["seconds"])) for sid, p, q in shows[x["id"]]]
        spans = sorted(((sid, p, q) for sid, p, q in spans if q - p > 0.3), key=lambda y: y[1])
        if not any(sid in times for sid, _, _ in spans):
            out.append(x)
            continue
        for sid, p, q in spans:
            if sid not in times:
                left = dict(x, id="", start=p, seconds=q - p, name=next((s["title"] for s in pr["project"]["scenes"] if s["id"] == sid), x["name"]))
                left.pop("over", None)
                out.append(left)
            elif sid not in done:
                out.append(piece(sid))
    for sid in times:
        if sid not in done:  # it was not in the film yet, so it follows the scene before it
            earlier = list(times)[:list(times).index(sid)]
            at = max((n for n, x in enumerate(out, 1) if x.get("take") == tid and x["name"] in {s["title"] for s in pr["project"]["scenes"] if s["id"] in earlier}), default=len(out))
            out.insert(at, piece(sid))
    joined = []
    for x in out:  # neighbours from one filmed take are one piece
        last = joined[-1] if joined else None
        if last and x["file"] == a["file"] == last["file"] and abs(last["start"] + last["seconds"] - x["start"]) < 0.05 and not x.get("over") and not last.get("over"):
            last["seconds"], last["name"] = x["start"] + x["seconds"] - last["start"], last["name"] + ", " + x["name"]
        else:
            joined.append(dict(x))
    pr["edit"] = clean_edit(joined)
    left = {x["file"]: shows[x["id"]] for x in rows}
    pr["shows"] = {x["id"]: {"file": x["file"], "scenes": shows.get(x["id"]) or left.get(x["file"], [])} for x in pr["edit"] if x["file"] != a["file"]}
    as_script(pr)
    return True


def group_rooms(pr):
    """What happens in one room is one take, also when a flashback in other clothes is shown in between. So a scene goes to an earlier
    group if somebody would have to change clothes for the scene before it, but not for that group. Nothing moves once a part is filmed."""
    if pr.get("by_hand"):
        return keep_groups(pr)
    if pr["project"]["split"] != "auto" or any(k.startswith("draft:") and not solo(k[6:]) and (a.get("file") or a.get("status") == "working") for k, a in pr["assets"].items()):
        return
    linked, groups, out, chosen = cast(pr), [], {}, pr.get("alone", {})
    aside = pr["apart"] = [s["id"] for s in pr["project"]["scenes"] if chosen.get(s["id"], is_flashback(s))]
    for s in pr["project"]["scenes"]:
        if s["id"] in aside:  # another room, filmed on its own and shown in between
            continue
        here = linked[s["id"]]
        now, last = {who: look(pr, who, s) for who in here["present"]}, groups[-1] if groups else None

        def fits_in(g):
            return all(g["wearing"].get(who, x) == x for who, x in now.items())

        def same_spot(g):
            return here["place"] in g["places"] and not all(elsewhere(pr, x, s) for x in g["scenes"])
        found = last if last and fits_in(last) else next((
            g for g in reversed(groups) if fits_in(g) and any(who in g["wearing"] for who in now) and same_spot(g)), None)
        if found is None:
            found = {"id": s["id"], "wearing": {}, "places": set(), "scenes": []}
        elif found is not last:
            groups.remove(found)
        if found is not last:
            groups.append(found)
        if found["id"] != s["id"]:
            out[s["id"]] = found["id"]
        found["wearing"].update(now)
        found["places"].add(here["place"])
        found["scenes"].append(s)
    # Only a group with other scenes in between has to be named; neighbours are filmed together anyway.
    ids = [s["id"] for s in pr["project"]["scenes"]]
    apart = set()
    for sid, root in out.items():
        i = ids.index(sid)
        if any(out.get(x, x) != root for x in ids[ids.index(root):i]):
            apart.add(root)
    pr["with"], pr["grouped"] = {sid: root for sid, root in out.items() if root in apart}, True


def filming(pr):
    """The scenes in the order they are filmed in: each one is followed by those that are filmed together with it."""
    scenes, root = pr["project"]["scenes"], roots(pr)
    return [x for s in scenes if s["id"] not in root for x in [s] + [y for y in scenes if root.get(y["id"]) == s["id"]]] if root else scenes


def takes(pr):
    """Neighbouring scenes are filmed together in one take, because the model
    keeps people and places steady within a take. A take is named after its
    first scene. pr["starts"] lists the scenes that begin a take; see settle()."""
    out = []
    for s in filming(pr):
        if not out or s["id"] in pr["starts"]:
            out.append({"id": s["id"], "seconds": 0, "scenes": []})
        out[-1]["scenes"].append(s)
        out[-1]["seconds"] += s["seconds"]
    return out


def settle(pr):
    """Decides where takes begin. What the model can film in one go (45 seconds with Kling) is one take, unless the person
    chose the parts themselves or somebody changes clothes. Anything longer is split by best_split()."""
    group_rooms(pr)
    p, before, limit = pr["project"], pr.get("starts") or [], longest(pr)
    filmed = any(k.startswith("draft:") and not solo(k[6:]) and (a.get("file") or a.get("status") == "working")
                 for k, a in pr["assets"].items())
    segments, change, root, single = [], changes(pr), roots(pr), pr.get("apart", [])
    for s in filming(pr):
        group = root.get(s["id"]) or (s["id"] if s["id"] in root.values() else None)
        last = segments and segments[-1][-1]["id"]
        # Scenes that are filmed together have a take of their own, apart from the scenes shown around them.
        if not segments or s["id"] in single or last in single or group != (root.get(last) or (last if last in root.values() else None)) or (
            p["split"] == "auto" and s["id"] in change if s["id"] in root else s["cut"] if p["split"] == "manual" else s["id"] in change):
            segments.append([])
        segments[-1].append(s)
    starts = []
    for seg in segments:
        ids = [s["id"] for s in seg]
        cuts = [ids.index(x) for x in before if x in ids[1:]]
        # Once something is filmed, keep the parts as they were if they still fit,
        # so that a small change does not make every finished draft useless.
        if not (filmed and cuts and len(cuts) + 1 == fewest_parts(seg, limit) and fits(seg, cuts, limit)):
            cuts = best_split(seg, limit)
        starts += [ids[0]] + [ids[c] for c in cuts]
    pr["starts"] = starts
    replan(pr)


def changes(pr):
    """{scene id: [who changed clothes]} for every scene that can't share a take with the scenes before it. Two pictures of one
    person in different clothes get mixed up by the model, so each take gets only one. Every change starts a take as late as possible."""
    out, wearing, linked = {}, {}, cast(pr)
    for s in filming(pr):
        if s["id"] in pr.get("apart", []):  # the next scene starts a take anyway
            wearing = {}
            continue
        now = {who: look(pr, who, s) for who in linked[s["id"]]["present"]}
        changed = [who for who in now if who in wearing and wearing[who] != now[who]]
        if changed:
            out[s["id"]], wearing = changed, {}
        wearing.update(now)
    return out


# A scene that is too long for the model gets a take of its own, and start() asks for a shorter one.

def fits(scenes, cuts, limit):
    edges = [0] + sorted(cuts) + [len(scenes)]
    return all(sum(min(s["seconds"], limit) for s in scenes[a:b]) <= limit for a, b in zip(edges, edges[1:]))


def fewest_parts(scenes, limit):
    parts, room = 1, limit
    for s in scenes:
        if min(s["seconds"], limit) > room:
            parts, room = parts + 1, limit
        room -= min(s["seconds"], limit)
    return parts


def best_split(scenes, limit):
    """Where to cut a script that is too long for one take. Every cut risks small
    differences in things and places, so: as few parts as possible, cuts where the
    two neighbouring scenes have least in common, and parts of similar length."""
    count, n = fewest_parts(scenes, limit), len(scenes)
    if count == 1:
        return []
    words = [set(re.findall(r"\w{4,}", (s["title"] + " " + s["prompt"]).lower())) for s in scenes]
    everywhere = {w for w in set().union(*words) if sum(w in x for x in words) > n / 2}
    words = [w - everywhere for w in words]

    def shared(i):
        a, b = words[i - 1], words[i]
        return len(a & b) / max(1, min(len(a), len(b)))
    most = max(shared(i) for i in range(1, n)) or 1
    ideal = sum(min(s["seconds"], limit) for s in scenes) / count
    best = {(0, 0): (0, [])}  # (scenes used, parts used) -> (cost, cuts)
    for end in range(1, n + 1):
        for part in range(1, count + 1):
            options = []
            for start in range(end):
                length = sum(min(s["seconds"], limit) for s in scenes[start:end])
                if length <= limit and (start, part - 1) in best:
                    cost, cuts = best[(start, part - 1)]
                    cost += 2 * ((length - ideal) / ideal) ** 2 + (shared(start) / most if start else 0)
                    options.append((cost, cuts + ([start] if start else [])))
            if options:
                best[(end, part)] = min(options)
    return best[(n, count)][1]


# ---------- series and what their videos share ----------
# state["series"] = [{"id", "title"}], and every video and every library item has a "series".
# state["library"]["assets"] = {"person:<id>", "place:<id>" or "thing:<id>": {"name", "about", "file", "series", ...}}.
# It has the shape of a project, so that work() can make a picture for it. More fields of an item:
#   "more": other pictures of a place or a thing, from different angles, or more of the user's own photos of a person
#   "owner": the library key of the person that a thing belongs to
#   "only": the id of the one video that a person appears in
# A video's "lead" is the library key of its main character, or "" if that person stays out of the library.
# "lead_text" is what the library said about them then, so a video that changes their looks can be told apart.
# The video keeps its own copy of the picture, so a new avatar doesn't make finished videos outdated.

# A series also has an "ending", the text of the end screen of its videos ("" for none).
# A video's own "ending" is {"use": "series", "own" or "none", "text": its own text}.

ENDING = "To be continued…\nStay tuned for what happens next"
ENDING_SECONDS = 3
NAMELESS = "Main character"  # what a main character is called until they get a name
MOST_ANGLES = 5  # pictures of one person, place or thing
BAGS = {"bag", "handbag", "purse", "tote", "clutch"}  # words that scripts swap freely


def library():
    return state.setdefault("library", {"id": "library", "assets": {}})


def shelf(pr):
    """The people, places and things that this video can use. Outfits are in the library too, see outfits()."""
    return {k: a for k, a in library()["assets"].items() if a["series"] == pr["series"] and a.get("only") in (None, pr["id"])
            and not k.startswith("outfit:")}


def add_series(title):
    if len(state["series"]) >= 100:
        raise Problem("There are too many series.")
    state["series"].append({"id": os.urandom(4).hex(), "title": title[:80]})
    return state["series"][-1]["id"]


def series_of(pr):
    return next(x for x in state["series"] if x["id"] == pr["series"])


def letters_of(pr):
    """The lettering of the series for covers, subtitles and end screens; see finish.LETTERS."""
    name = series_of(pr).get("letters")
    return name if name in finish.LETTERS else "modern"


def ending_text(pr):
    own = pr.get("ending") or {"use": "series"}
    text = {"series": series_of(pr).get("ending", ENDING), "own": own.get("text", ""), "none": ""}[own["use"]]
    return text.strip()


def ending_source(pr):
    """The video that the end screen follows: the one with subtitles, if they belong to the newest version."""
    video, subs = finished(pr), pr["assets"].get("subtitles", {})
    if video and subs.get("file") and subs.get("mode") == mode() and (
            subs.get("of") == video["file"] or subs.get("made_from") == signature(pr, "subtitles")):
        return subs["file"]
    return video["file"] if video else None


def start_first_series():
    """Before series existed, all videos shared one library. That becomes the first series,
    and its main character gets an avatar in the library too."""
    if "series" in state:
        return
    backup = DATA / "state-before-series.json"
    if STATE_FILE.exists() and not backup.exists():
        shutil.copy2(STATE_FILE, backup)
    state["series"] = []
    sid = add_series("My series")
    for item in state["projects"] + list(library()["assets"].values()):
        item["series"] = sid
    for pr in state["projects"]:
        if pr["assets"].get("character", {}).get("file"):
            keep_lead(pr, "")
            break
    save_state()


def keep_lead(pr, name):
    """Puts the main character of a video into the library, for all videos that use the same picture."""
    hero = pr["assets"].get("character", {})
    if not hero.get("file") or hero.get("status") == "working":
        raise Problem("Wait until the main character has a picture.")
    key = add_to_library(pr, "person", name.strip() or NAMELESS, pr["project"]["character"])
    library()["assets"][key].update({k: hero.get(k) for k in ("file", "own", "mode")}, status="ready", error=None)
    for other in state["projects"]:
        if other["series"] == pr["series"] and not other.get("lead") and other["assets"].get("character", {}).get("file") == hero["file"]:
            other["lead"], other["lead_text"] = key, library()["assets"][key]["about"]


def use_lead(pr, key):
    """Makes somebody from the library the main character of this video."""
    item = shelf(pr).get(key)
    if not item or not key.startswith("person:") or not has_picture(item) or item["status"] == "working":
        raise Problem("Choose a person who has a picture.")
    if pr["assets"].get("character", {}).get("status") == "working":
        raise Problem("The character is still being made. Wait for it.")
    pr["assets"]["character"] = {"status": "ready", "error": None, "file": item["file"], "own": True, "mode": item["mode"]}
    if pr.get("lead") != key:  # the same person again keeps this video's own words, such as other clothes
        pr["lead"] = key
        pr.pop("lead_names", None)
        clothes = {k: v for k, v in pr["project"]["clothes"].items() if k not in ("lead", key)}
        set_project(pr, dict(pr["project"], character=item["about"].strip() or pr["project"]["character"], clothes=clothes))
        pr["lead_text"] = pr["project"]["character"]


def keep_filmed(change, who=None):
    """Calls change(), which words prompts differently or adds photos of somebody. What is filmed already stays accepted, so nobody
    has to film a good take again. The change counts from the next filming on. who = the person it is about, if it is only one."""
    fitting = []
    for pr in state["projects"]:
        if who and pr.get("lead") != who and not any(who in x["people"] for x in cast(pr).values()):
            continue
        here = {"draft:" + t["id"] for t in takes(pr)}
        for k, a in pr["assets"].items():
            if k in here and a.get("file") and signature(pr, k) in (a.get("made_from"), a.get("accepted")):
                fitting.append((pr, k, a, "accepted"))
            if k in here and a.get("next_made_from") and a["next_made_from"] == signature(pr, k):  # being filmed right now
                fitting.append((pr, k, a, "next_made_from"))
    change()
    for pr, k, a, field in fitting:
        if field == "next_made_from" or signature(pr, k) != a.get("made_from"):
            a[field] = signature(pr, k)


def photos_of(pr, who):
    """The user's own photos of somebody, the main one first. They decide what the person looks like, and not the text. Empty for
    somebody whose picture the app made from the text. state["photos_first"] is missing in data from before this rule."""
    item = library()["assets"].get(pr.get("lead") if who == "lead" else who, {})
    if not state.get("photos_first") or not item.get("own") or not item.get("file"):
        return []
    if who == "lead" and item["file"] != pr["assets"].get("character", {}).get("file"):
        return []  # this video has a picture of its own
    return [item["file"]] + item.get("more", [])


def remember_lead_texts():
    """Videos from before "lead_text" get it now. It can change how a prompt is worded, but what is
    filmed already stays accepted."""
    for pr in state["projects"]:
        if pr.get("lead") in library()["assets"] and "lead_text" not in pr:
            drafts = [(k, a) for k, a in pr["assets"].items() if k.startswith("draft:") and a.get("file")
                      and k[6:] in [t["id"] for t in takes(pr)] and signature(pr, k) in (a.get("made_from"), a.get("accepted"))]
            waiting = [(k, a) for k, a in pr["assets"].items() if a.get("next_made_from") and a["next_made_from"] == signature(pr, k)]
            pr["lead_text"] = library()["assets"][pr["lead"]]["about"]
            for k, a in drafts:
                if signature(pr, k) != a.get("made_from"):
                    a["accepted"] = signature(pr, k)
            for k, a in waiting:  # being filmed right now
                a["next_made_from"] = signature(pr, k)


def lead_names(pr):
    """What the scenes may call the main character, besides she or he."""
    name = library()["assets"].get(pr.get("lead"), {}).get("name", "").strip()
    return ([name] if name and name != NAMELESS else []) + pr.get("lead_names", [])


def avatar(pr, who):
    """The picture of somebody without a change of clothes. who = "lead" or a person in the library."""
    item = pr["assets"].get("character", {}) if who == "lead" else shelf(pr).get(who, {})
    return item["file"] if has_picture(item) and item.get("status") != "working" else None


def footage(pr, mine=False):
    """[{"video", "label", "file", "start", "seconds"}]: everything that was filmed for this video, older takes included. Without mine=True
    also what the other videos of this series have filmed, scene by scene."""
    out, titles = [], {s["id"]: s["title"] for s in pr["project"]["scenes"]}
    for key, a in pr["assets"].items():
        for v in [a] + a.get("versions", []) if key.startswith("draft:") else []:
            if v.get("file") and v.get("mode") == mode() and v.get("model") != "clip":
                known = [titles[x] for x in v.get("scenes") or [] if x in titles]
                cut = cut_of(pr, v["file"])
                out.append({"video": pr["project"]["title"], "own": True, "label": ", ".join(known) or "From an earlier script", "text": "", "made": made_at(v["file"]), "raw": v["file"],
                            "take": key.partition(":")[2], "file": shown(pr, v["file"]), "start": 0, "seconds": round((v.get("seconds") or seconds_of(v["file"])) - cut["sound"], 1)})
    out.sort(key=lambda x: -x["made"])
    if mine:
        return out
    for other in reversed(state["projects"]):
        if other is pr or other["series"] != pr["series"] or other.get("removed"):
            continue
        titles = {s["id"]: (n, s) for n, s in enumerate(other["project"]["scenes"], 1)}
        for t in takes(other):
            a = other["assets"].get("draft:" + t["id"], {})
            if not a.get("file") or a.get("mode") != mode():
                continue
            best, at = best_file(other, t), 0
            for sid in scenes_of(other, t["id"], a):
                n, s = titles[sid]
                start = max(0, at - best["skipped"])
                at += s["seconds"]
                out.append({"video": other["project"]["title"], "label": "Scene %d, %s" % (n, s["title"]), "text": s["title"] + " " + s["prompt"],
                            "file": best["file"], "start": round(start, 1), "seconds": max(3, round(at - best["skipped"] - start))})
            for v in [a] + a.get("versions", []):
                if v.get("mode") == mode():
                    out.append({"video": other["project"]["title"], "label": "Whole take from %s" % time.strftime("%b %d, %H:%M", time.localtime(made_at(v["file"]) / 1000)),
                                "text": "", "file": shown(other, v["file"]), "start": 0, "seconds": min(LONGEST_TAKE, v.get("seconds") or LONGEST_TAKE)})
    return [x for x in out if (MEDIA / x["file"]).is_file()]


def raw_of(name):
    """(the filmed file, seconds left out at its start) for a file that the page shows. The page shows a copy without the opening."""
    return next(((raw, c["sound"]) for x in state["projects"] for raw, c in x.get("cuts", {}).items() if c["file"] == name), (name, 0))


def readable(raw):
    """(file to show, seconds left out at its start, is it 1080p) for a filmed file: the 1080p version if there is one, without the opening."""
    made = hashlib.sha256(json.dumps([mode(), raw]).encode()).hexdigest()[:16]  # as in signature() for "final"
    sharp = next((f["file"] for x in state["projects"] for key, a in x["assets"].items() if key.startswith("final:")
                  for f in [a] + a.get("versions", []) if f.get("file") and f.get("made_from") == made), None)
    for name in [sharp, raw] if sharp else [raw]:
        cut = next((x["cuts"][name] for x in state["projects"] if name in x.get("cuts", {})), None)
        file = cut["file"] if cut else name
        if (MEDIA / file).is_file():
            return file, cut["sound"] if cut else 0, name == sharp
    return raw, 0, False


def timeline(pr):
    """The pieces of the film in the order they are seen; see clean_edit(). As long as nobody changed them (pr["edit"] is None) they
    are the filmed parts in the order of the story. "n" is the number of the part in that case."""
    out = [dict(pr["recap"], id="recap", recap=True)] if pr.get("recap") else []
    if pr.get("edit") is not None:
        return out + pr["edit"]
    for x in pieces(pr):
        a = pr["assets"].get("draft:" + x["take"]["id"], {})
        out.append({"id": x["scene"]["id"], "take": x["take"]["id"], "n": x["n"], "file": a.get("file") if a.get("mode") == mode() else None,
                    "start": x["from"], "seconds": round(x["to"] - x["from"], 3), "name": ", ".join(x["titles"]), "filmed": a.get("seconds"), "planned": x["take"]["seconds"]})
    return out


def shown_piece(x):
    """A piece as the page shows it: with the file it plays, and times that count from the start of that file."""
    if not x["file"]:
        return dict(x, ready=False)
    file, skipped, sharp = readable(x["file"])
    begin = max(0, x["start"] - skipped)
    return dict(x, file=file, start=round(begin, 3), seconds=round(max(0, x["start"] + x["seconds"] - skipped - begin), 3), sharp=sharp, ready=(MEDIA / file).is_file())


def spans_of(pr, x):
    """[[scene id, from, to]] of a piece of the film, in seconds of its file."""
    kept = (pr.get("shows") or {}).get(x.get("id"), {})
    if kept and kept["file"] == x.get("file"):  # from before the takes were put together differently
        return kept["scenes"]
    return [[sid, p, q] for sid, (p, q) in scene_times(pr, x["take"], x.get("file")).items()] if x.get("take") else []


def scenes_in(pr, x):
    """[[scene id, from, to]]: the scenes that a piece of timeline() shows, in seconds of what the page plays of it."""
    if x.get("recap") or not x.get("take"):
        return []
    end, late = x["start"] + x["seconds"], x["seconds"] - shown_piece(x)["seconds"] if x.get("file") else 0
    out = []
    for sid, first, last in spans_of(pr, x):
        begins, ends = max(first, x["start"] + late), min(last, end)
        if ends - begins > 0.3:
            out.append([sid, round(begins - x["start"] - late, 3), round(ends - x["start"] - late, 3)])
    return sorted(out, key=lambda y: y[1])


def scene_times(pr, tid, file=None):
    """{scene id: (from, to)}: where the scenes are in one version of a take, in seconds of that file. No file = the current version."""
    a = pr["assets"].get("draft:" + tid, {})
    if solo(tid):
        v = next((v for v in [a] + a.get("versions", []) if v.get("file") and file in (None, v["file"])), None)
        return {solo(tid): (0, v.get("seconds") or seconds_of(v["file"]))} if v else {}
    v = next((v for v in a.get("versions", []) if file and v["file"] == file and file != a.get("file")), None)
    if not v and pr.get("by_hand") and a.get("file") and file in (None, a["file"]) and a.get("scenes") and a["scenes"] != [s["id"] for t in takes(pr) if t["id"] == tid for s in t["scenes"]]:
        v, file = a, a["file"]  # filmed before the person put this take together differently
    if not v:
        return {sid: (p["from"], p["to"]) for sid, p in scene_pieces(pr).items() if p["take"]["id"] == tid}
    ids, cuts, at, out = scenes_of(pr, tid, v), pr.get("scene_cuts", {}).get(file, {}), 0, {}
    seconds = {s["id"]: s["seconds"] for s in pr["project"]["scenes"]}
    if not ids and pr.get("by_hand") and v.get("scenes") and all(x in seconds for x in v["scenes"]) and sum(seconds[x] for x in v["scenes"]) == v.get("seconds"):
        ids = v["scenes"]
    if not ids:  # the script asks for another length now, which matters only if several scenes share the take
        one = v.get("scenes") or []
        return {one[0]: (0, v.get("seconds") or seconds_of(file))} if one == [tid] else {}
    for sid in ids:
        end = at + seconds[sid]
        out[sid] = (cuts.get(str(at), at), cuts.get(str(end), end))
        at = end
    return out


def choose_for_scene(pr, key, name, sid):
    """Shows one scene of the film from another version of its take. Nothing is filmed: the film is cut from both versions."""
    tid = key.partition(":")[2]
    a, t = pr["assets"].get(key) or {}, take_by_id(pr, tid)
    # The scene can be shown from its take or from its extra take, and goes from one to the other.
    home = next(x["id"] for x in takes(pr) if sid in [s["id"] for s in x["scenes"]])
    places, extra = (home, "solo" + sid), any(x.get("take") == "solo" + sid for x in pr.get("edit") or [])
    version = next((v for v in [a] + a.get("versions", []) if v.get("file") == name and v.get("mode") == mode()), None)
    if not version or sid not in [s["id"] for s in t["scenes"]]:
        raise Problem("That version is gone. Reload the page.")
    if version is not a and len(t["scenes"]) == 1 and scenes_of(pr, tid, version) == [sid] and not solo(tid) and not extra:
        return choose(pr, key, name)
    if a.get("status") == "working":
        raise Problem("Wait until this part is finished, then choose.")
    new, out, found = scene_times(pr, tid, name).get(sid), [], False
    if not new:
        raise Problem("That version does not show this scene.")
    title = next(s["title"] for s in t["scenes"] if s["id"] == sid)
    for row in [dict(x) for x in timeline(pr) if not x.get("recap")]:
        old, begin, end = scene_times(pr, row["take"], row["file"]).get(sid) if row["take"] in places and row["file"] else None, row["start"], row["start"] + row["seconds"]
        if not old or min(old[1], end) - max(old[0], begin) < 0.3:
            out.append(row)
            continue
        b, e = old[0] if old[0] - begin >= 0.3 else begin, old[1] if end - old[1] >= 0.3 else end
        start = new[0] + max(0, b - old[0])  # a piece that was made shorter by hand stays shorter
        stop = new[1] if e >= old[1] - 0.05 else min(new[1], start + e - b)
        mine = dict(row, file=name, take=tid, start=start, seconds=max(0.3, stop - start), name=title, pick=version is not a)
        for part, first, last in ((dict(row), begin, b), (mine, b, e), (dict(row), e, end)):
            if last - first < 0.3:
                continue
            if part is not mine:
                part.update(start=first, seconds=last - first)
            over = part.pop("over", None)
            if over and first <= begin + over["at"] < last:
                at = begin + over["at"] - first
                part["over"] = dict(over, at=at, seconds=min(over["seconds"], max(0.3, part["seconds"] - at)))
            out.append(part)
        found = True
    if not found:
        raise Problem("This scene is not in the film.")
    pr["edit"] = clean_edit(out)
    as_script(pr)
    join_again(pr)


def as_script(pr):
    """Forgets a cut that shows just the same as the parts in the order of the story."""
    def joined(rows):
        out = []
        for x in rows:
            last = out[-1] if out else None
            if x.get("over") or x.get("pick"):
                return None
            if last and last[0] == x["file"] and last[3] == x["take"] and abs(last[2] - x["start"]) < 0.05:
                last[2] = x["start"] + x["seconds"]
            else:
                out.append([x["file"], x["start"], x["start"] + x["seconds"], x["take"]])
        return out
    rows, pr["edit"] = pr.get("edit"), None
    plain, cut = joined([x for x in timeline(pr) if not x.get("recap")]), joined(rows or [])
    if cut is None or len(cut) != len(plain) or any(x[0] != y[0] or x[3] != y[3] or abs(x[1] - y[1]) > 0.05 or abs(x[2] - y[2]) > 0.05 for x, y in zip(cut, plain)):
        pr["edit"] = rows


def change_edit(pr, rows):
    """Cuts the film in another way. rows as in timeline(), but with the files and the times that the page shows. None = the parts in
    the order of the story again."""
    def as_filmed(x):
        if x.get("scene") and not x.get("file"):  # a scene that was not in the film: from its take, filmed or not
            p = scene_pieces(pr).get(x["scene"])
            if not p:
                raise Problem("This scene is not there any more.")
            a, tid = pr["assets"].get("draft:" + p["take"]["id"], {}), p["take"]["id"]
            first, last = (scene_times(pr, tid).get(x["scene"]) if a.get("file") and a.get("mode") == mode() else None) or (None, None)
            return {"file": a["file"] if last else None, "take": tid, "start": first if last else p["from"], "seconds": last - first if last else p["to"] - p["from"],
                    "name": next(s["title"] for s in pr["project"]["scenes"] if s["id"] == x["scene"])}
        if not x.get("file"):
            return x
        if not re.fullmatch(r"[\w-]+\.mp4", str(x["file"])) or not (MEDIA / x["file"]).is_file():
            raise Problem("“%s” is gone. Reload the page." % (x.get("name") or "That film"))
        start, length = number(x.get("start"), 0, 3600, 3), seconds_of(x["file"])
        if start > length - 0.3:
            raise Problem("“%s” ends after %.1f seconds. Let the piece begin earlier." % (x.get("name") or "That film", length))
        raw, skipped = next(((r, c["sound"]) for r, c in [(r, c) for p in state["projects"] for r, c in p.get("cuts", {}).items()] if c["file"] == x["file"]), (x["file"], 0))
        final = next((a for p in state["projects"] for k, a in p["assets"].items() if k.startswith("final:") for v in [a] + a.get("versions", []) if v.get("file") == raw), None)
        if final:  # the page shows the 1080p version, and the draft is what a piece is named after
            for p in state["projects"]:
                for k, a in p["assets"].items():
                    for v in [a] + a.get("versions", []) if k.startswith("draft:") else []:
                        if v.get("file") and readable(v["file"])[0] == x["file"]:
                            raw = v["file"]
        return dict(x, file=raw, start=start + skipped, seconds=min(number(x.get("seconds"), 0.3, 300, 3), length - start))
    if rows is not None:
        rows = clean_edit(dict(as_filmed(x), over=as_filmed(x["over"]) if x.get("over") else None) for x in rows if not x.get("recap"))
        if not rows:
            raise Problem("Keep at least one piece in the film.")
    elif any(a.get("file") and a.get("scenes") and a["scenes"] != [s["id"] for s in t["scenes"]] for t in takes(pr) for a in [pr["assets"].get("draft:" + t["id"], {})]) and pr.get("by_hand"):
        raise Problem("Film the scenes that you put together first. Until then the film shows them from the earlier takes.")
    pr["edit"] = rows
    replan(pr)


def place_solo(pr, tid):
    """The extra take of a scene is ready, so the film shows it in place of that scene. If the take around it is not filmed yet, this
    waits until it is."""
    a, sid = pr["assets"].get("draft:" + tid, {}), solo(tid)
    a["waits"] = not any(x["file"] and sid in scene_times(pr, x["take"], x["file"]) for x in timeline(pr) if x.get("take"))
    if not a["waits"]:
        choose_for_scene(pr, "draft:" + tid, a["file"], sid)


def follow_draft(pr, tid, old):
    """A part was filmed, or another version of it chosen. The pieces that were cut from the old version are now cut from the new one."""
    if solo(tid):
        return place_solo(pr, tid)
    rows, a = pr.get("edit"), pr["assets"]["draft:" + tid]
    if rows is None or (pr.get("shows") and take_over(pr, tid)):
        return
    picked = [x for x in rows if x.get("pick") and x["take"] == tid]
    for x in picked:  # a scene from an older version. The new one takes its place, until the person chooses again
        shows = {sid: min(q, x["start"] + x["seconds"]) - max(p, x["start"]) for sid, (p, q) in scene_times(pr, tid, x["file"]).items()}
        new = scene_times(pr, tid).get(max(shows, key=shows.get)) if shows else None
        if new:
            x.pop("pick")
            x.update(file=a["file"], start=new[0], seconds=round(new[1] - new[0], 3))
    cuts, now = pr.get("scene_cuts", {}).get(old, {}), pr.get("scene_cuts", {}).get(a["file"], {})
    moved = {round(v, 3): now[k] for k, v in cuts.items() if k in now}
    was, will = scene_times(pr, tid, old) if old else {}, scene_times(pr, tid)
    moved.update({round(p, 3): q for sid in was if sid in will for p, q in zip(was[sid], will[sid])})
    long = a.get("seconds") or seconds_of(a["file"])
    before = next((v.get("seconds") for v in a.get("versions", []) if v["file"] == old), None) or (seconds_of(old) if old else 0)
    if old and not any(old in (r["file"], (r.get("over") or {}).get("file")) for r in rows):
        return as_script(pr) if picked else None
    for r in rows:
        for x in [r, r.get("over") or {}]:
            if (old and x.get("file") == old) or (not old and x is r and not r["file"] and r["take"] == tid):
                end = x["start"] + x["seconds"]
                start, end = moved.get(round(x["start"], 3), x["start"]), long if not old or end > before - 0.3 else moved.get(round(end, 3), end)
                start = min(start, max(0, long - 1))
                x.update(file=a["file"], start=round(start, 3), seconds=round(max(0.3, min(end, long) - start), 3))
    if not any(r["take"] == tid for r in rows):  # filmed for the first time, so it goes after the part before it
        order, scenes = [t["id"] for t in takes(pr)], a.get("scenes") or [tid]
        earlier = order[:order.index(tid)] if tid in order else order
        at = max([n for n, r in enumerate(rows, 1) if r["take"] in earlier], default=len(rows))
        rows.insert(at, {"file": a["file"], "take": tid, "start": 0, "seconds": long, "name": ", ".join(s["title"] for s in pr["project"]["scenes"] if s["id"] in scenes)})
    pr["edit"] = clean_edit(rows)
    if picked:
        as_script(pr)


def join_again(pr):
    """Joins the film by itself after something in it changed. That is free, so it needs no button."""
    film = pr["assets"].get("film", {})
    if in_one_piece(pr) or film.get("status") == "working" or film.get("made_from") == signature(pr, "film"):
        return
    if all(shown_piece(x)["ready"] and x.get("filmed") == x.get("planned") for x in timeline(pr)):
        start(pr, "film", [])


def outfits(pr, who, also=()):
    """{library key: outfit} of everything made from this person's avatar. An outfit is a picture of the same person in other
    clothes: {"about": the clothes, "base": the avatar it was made from, "ok": the user approved it}. Because it belongs to the
    avatar and not to a video, every video with this person can use it, and a new avatar starts without outfits."""
    base = avatar(pr, who)
    return {k: a for k, a in library()["assets"].items() if base and k.startswith("outfit:") and a["base"] == base
            and a["series"] == pr["series"] and (not a.get("hidden") or k in also)}


def same_clothes(a, b):
    a, b = (" ".join(x.lower().split()).rstrip(".") for x in (a, b))
    return a == b


def worn(pr, who):
    """The approved outfit picture that this person is filmed with here, or None. It stops counting when the clothes
    or the avatar change."""
    item, base = library()["assets"].get(pr.get("outfits", {}).get(who)), avatar(pr, who)
    fits = item and base and item["base"] == base and has_picture(item) and same_clothes(item["about"], pr["project"]["clothes"].get(who, ""))
    return item if fits else None


def look(pr, who, scene):
    """What somebody wears in a scene: the library key of an outfit, "avatar" for the clothes of their avatar,
    or None for what they wear in the whole video."""
    chosen = scene.get("wears", {}).get(who)
    if chosen == "avatar":
        return chosen if avatar(pr, who) and pr["project"]["clothes"].get(who) else None
    item, base = library()["assets"].get(chosen), avatar(pr, who)
    if not item or not base or item["base"] != base or not item.get("ok") or not has_picture(item):
        return None
    return None if item is worn(pr, who) else chosen


def looks(pr, t, who):
    """{look: [numbers of the shots]} of somebody in a take."""
    out, linked = {}, cast(pr)
    for n, s in enumerate(t["scenes"], 1):
        if who in linked[s["id"]]["present"]:
            out.setdefault(look(pr, who, s), []).append(n)
    return out


def picture_of(pr, who, wears):
    if wears and wears != "avatar":
        return library()["assets"][wears]["file"]
    if wears is None and worn(pr, who):
        return worn(pr, who)["file"]
    if who == "lead":
        return pr["assets"].get("character", {}).get("file")
    item = library()["assets"][who]
    return item["file"] if has_picture(item) else None


def undecided(pr, who):
    """The key of an outfit for the present clothes that is being made or waits for approval."""
    text = pr["project"]["clothes"].get(who, "")
    return next((k for k, a in outfits(pr, who).items() if text and not a.get("ok") and same_clothes(a["about"], text)
                 and (a["status"] == "working" or has_picture(a))), None)


def change_outfit(pr, body):
    action, who = body.get("action"), str(body.get("who"))
    text, mine = pr["project"]["clothes"].get(who, "").strip(), outfits(pr, who)
    if action == "make":
        if not avatar(pr, who):
            raise Problem("This person needs a picture first.")
        if not text:
            raise Problem("Describe the clothes first.")
        if any(a["status"] == "working" and same_clothes(a["about"], text) for a in mine.values()):
            return
        # A picture that was not approved is replaced. An approved one stays, because videos may be filmed with it.
        key = next((k for k, a in mine.items() if not a.get("ok") and same_clothes(a["about"], text)), None)
        key = key or add_to_library(pr, "outfit", "", text)
        library()["assets"][key].update(base=avatar(pr, who), status="working", error=None, own=False)
        pool.submit(work, library(), key)
        return
    key = str(body.get("key"))
    item = mine.get(key)
    if not item or item["status"] == "working":
        raise Problem("This picture is gone or still being made. Reload the page.")
    if action == "use":
        if not has_picture(item):
            raise Problem("This picture is not ready.")
        item["ok"] = True
        pr.setdefault("outfits", {})[who] = key
        if not same_clothes(item["about"], text):  # one from an earlier video, which brings its description along
            set_project(pr, dict(pr["project"], clothes=dict(pr["project"]["clothes"], **{who: item["about"]})))
        else:
            settle(pr)
    elif action == "keep":  # for single scenes, while the rest of the video stays as it was
        if not has_picture(item):
            raise Problem("This picture is not ready.")
        item["ok"] = True
        usual = library()["assets"].get(pr.get("outfits", {}).get(who))
        if same_clothes(item["about"], text):
            before = usual["about"] if usual and usual["base"] == item["base"] else ""
            set_project(pr, dict(pr["project"], clothes=dict(pr["project"]["clothes"], **{who: before})))
    elif action == "remove":
        if item.get("ok"):  # other videos may be filmed with it, so it only leaves the list
            item["hidden"] = True
        else:
            del library()["assets"][key]
    else:
        raise Problem("Unknown step.")


def use_outfit_picture(pr, who, raw):
    """The user's own picture of somebody in the clothes of this video, instead of a made one."""
    name = "outfit-own-%s-%d.jpg" % (os.urandom(2).hex(), time.time() * 1000)
    save_picture(raw, name)
    with lock:
        text = pr["project"]["clothes"].get(who, "").strip()
        if not avatar(pr, who):
            raise Problem("This person needs an avatar first.")
        if not text:
            raise Problem("Describe the clothes first.")
        waiting = undecided(pr, who)
        if waiting and library()["assets"][waiting]["status"] == "working":
            raise Problem("A picture is being made right now. Wait for it.")
        if waiting:
            del library()["assets"][waiting]
        key = add_to_library(pr, "outfit", "", text)
        library()["assets"][key].update(base=avatar(pr, who), status="ready", file=name, own=True, mode=mode(), error=None, ok=False)
        save_state()


def set_opening(pr, source, back):
    """This video goes on from the last picture of another one. back = how many seconds before its end that picture is."""
    with lock:
        film = finished(source)
        if source is pr or not film:
            raise Problem("Choose a finished video.")
    back = number(back, 0, max(0, seconds_of(film["file"]) - 1))
    name = "opening-%s-%d.jpg" % (pr["id"], time.time() * 1000)
    still(film["file"], seconds_of(film["file"]) - back, MEDIA / name)
    with lock:
        first, recap = pr.get("opening", {}).get("from") != source["id"], pr.get("recap")
        pr["opening"] = {"from": source["id"], "back": back, "file": name}
        if first:
            keep_clothes(pr, source)
        save_state()
    if first and recap:
        set_recap(pr, recap["seconds"])


def set_recap(pr, seconds):
    """Begins the film with the last seconds of the previous episode, as they were filmed. seconds = 0 takes them out."""
    with lock:
        source = next((x for x in state["projects"] if x["id"] == (pr.get("opening") or {}).get("from")), None)
        film, seconds = source and finished(source), int(number(seconds, 0, LONGEST_TAKE))
    row = None
    if seconds:
        if not film:
            raise Problem("Choose a finished video.")
        length = seconds_of(film["file"])
        seconds = max(3, min(seconds, int(length)))
        begin = max(0, length - seconds)
        # Not with the last moments of the scene before: a cut right after the start becomes the start.
        cut = begin and near_cut(film["file"], begin + 0.2, 0.2)
        raw, skipped = raw_of(film["file"])
        row = {"file": raw, "take": "", "start": round((cut or begin) + skipped, 3), "seconds": round(length - (cut or begin), 3), "name": "Recap of “%s”" % (source["project"]["title"] or "Untitled")}
    with lock:
        pr.pop("recap", None)
        if row:
            pr["recap"] = dict(row, asked=seconds)
        save_state()
        join_again(pr)


def keep_clothes(pr, source):
    """Dresses everybody as in the last scene of the other video, unless this video says already what they wear."""
    clothes, last = dict(pr["project"]["clothes"]), source["project"]["scenes"][-1]
    for who in cast(source)[last["id"]]["present"]:
        person, wears = source.get("lead") if who == "lead" else who, look(source, who, last)
        here = "lead" if person == pr.get("lead") else person  # somebody can lead one video and be a guest in the other
        if not here or here in clothes or wears == "avatar" or avatar(pr, here) != avatar(source, who):
            continue
        outfit = wears or (source["outfits"][who] if worn(source, who) else None)
        text = library()["assets"][wears]["about"] if wears else source["project"]["clothes"].get(who)
        if text:
            clothes[here] = text
            if outfit:
                pr.setdefault("outfits", {})[here] = outfit
    set_project(pr, dict(pr["project"], clothes=clothes))


def add_to_library(pr, kind, name="", about=""):
    if len(library()["assets"]) >= 1000:
        raise Problem("The library is full.")
    key = "%s:%s" % (kind, os.urandom(4).hex())
    library()["assets"][key] = {"name": name[:60], "about": about[:1000], "status": "empty", "series": pr["series"]}
    return key


def script_text(pr):
    return "\n".join(s["title"] + "\n" + s["prompt"] for s in pr["project"]["scenes"])


def questions(pr):
    """People in the scenes that the app doesn't know yet, and a new main character. The page asks about each
    of them: will they appear again, and should they have an avatar?"""
    text, out = script_text(pr), []
    known = [a["name"].strip().lower() for k, a in shelf(pr).items() if k.startswith("person:")]
    known += [n.lower() for n in lead_names(pr) + pr.get("not_people", [])]
    looks = {f["name"].lower(): f for f in pr.get("found", []) if scenario.mentions(f["name"], text)}
    for name, about in scenario.animals(text):  # "Rex, a grey terrier": only one scene says so, and every take has to know
        looks.setdefault(name.lower(), {"name": name, "about": about})
    names = [f["name"] for f in looks.values()] + [n for n in scenario.speakers(text) if n.lower() not in looks]
    for name in names:
        if name.lower() not in known:
            earlier = next((a for a in library()["assets"].values() if a["series"] == pr["series"] and a.get("only")
                            and a["name"].strip().lower() == name.lower()), None)
            film = next((x["project"]["title"] for x in state["projects"] if earlier and x["id"] == earlier["only"]), "")
            out.append({"name": name, "about": looks.get(name.lower(), {}).get("about") or (earlier or {}).get("about", ""),
                        "earlier": film, "file": earlier.get("file") if earlier and has_picture(earlier) else None})
    hero = pr["assets"].get("character", {})
    if "lead" not in pr and hero.get("file") and hero.get("status") == "ready":
        out.insert(0, {"name": "", "lead": True, "file": hero["file"]})
    return out


def answer(pr, body):
    """What the person said about one of the questions."""
    said, name = body.get("answer"), str(body.get("name") or "")[:60]
    asked = next((q for q in questions(pr) if q["name"] == name), None)
    if not asked:
        raise Problem("This was answered already. Reload the page.")
    if asked.get("lead"):
        if said == "again":
            return keep_lead(pr, str(body.get("called") or ""))
        pr["lead"] = ""
        return
    if said == "nobody":
        pr.setdefault("not_people", []).append(name)
    elif said == "main":
        item = library()["assets"].get(pr.get("lead"))
        if item and item["name"] == NAMELESS:
            item["name"] = name
        else:
            pr.setdefault("lead_names", []).append(name)
    elif said in ("again", "avatar", "once"):
        about = str(body.get("about") or "").strip()
        if said == "avatar" and not about:
            raise Problem("Describe how %s looks first." % name)
        earlier = next((k for k, a in library()["assets"].items() if a["series"] == pr["series"] and a.get("only")
                        and a["name"].strip().lower() == name.lower()), None)
        if said != "once" and earlier:  # was in one video, and now comes back
            key = earlier
            library()["assets"][key].pop("only")
            library()["assets"][key]["about"] = about[:1000]
        else:
            key = add_to_library(pr, "person", name, about)
        if said == "once":
            library()["assets"][key]["only"] = pr["id"]
        if said == "avatar":
            make_avatar(pr, key)
    else:
        raise Problem("Unknown answer.")


def has_thing(item, words, present):
    """Is this thing in a scene? Yes if the scene names it, such as "Blue Moon bag" or only "Blue Moon".
    If the person it belongs to is there, one word of the name is enough: "Dana puts down the bag"."""
    name = item["name"].strip()
    brand = name.rpartition(" ")[0]
    if scenario.mentions(name, words) or (" " in brand and scenario.mentions(brand, words)):
        return True
    parts = set(re.findall(r"\w{3,}", name.lower()))
    if parts & BAGS:
        parts |= BAGS
    return item.get("owner") in present and any(re.search(r"\b%s(?:s|es)?\b" % re.escape(w), words, re.I) for w in parts)


def cast(pr):
    """{scene id: {"place": library key or None, "people": [library keys], "things": [library keys],
    "present": the people and "lead", if the main character is there}}.
    People are found by their name in the scene, things by has_thing(), unless the person switched them."""
    items, out, before = shelf(pr), {}, None
    for s in pr["project"]["scenes"]:
        place = s["place"]
        if place == "auto":
            title = s["title"].lower()

            def fits(key):
                name = re.sub(r"\W+", "", items[key]["name"].lower())
                if len(name) > 5 and name in re.sub(r"\W+", "", title):  # "Livingroom" and "Living room"
                    return 9
                return sum(bool(re.search(r"\b%s\b" % re.escape(w), title))
                           for w in re.findall(r"\w{4,}", items[key]["name"].lower()))
            places = [k for k in items if k.startswith("place:") and fits(k)]
            place = max(places, key=fits) if places else before if scenario.SAME_PLACE.search(title) else None
        place = place if place in items else None
        before = place
        words = s["title"] + "\n" + s["prompt"]
        people = [k for k, a in items.items() if k.startswith("person:") and k != pr.get("lead")
                  and s.get("people", {}).get(k, a["name"] != NAMELESS and scenario.mentions(a["name"], words))]
        lead = s.get("people", {}).get("lead", True)
        present = people + ([pr["lead"]] if lead and pr.get("lead") else [])
        out[s["id"]] = {"place": place, "people": people, "things": [
            k for k, a in items.items() if k.startswith("thing:")
            and s.get("things", {}).get(k, bool(a["name"].strip()) and has_thing(a, words, present))],
            "present": (["lead"] if lead else []) + people}
    return out


def has_picture(item):
    return bool(item.get("file")) and (item.get("own") or item.get("mode") == mode())


def wanted_pictures(pr, t):
    """[(library key or "lead", look, file)] of every picture that would help a take, the most important ones first:
    the main character, then one of everybody in what they wear, every place and every thing, and then more photos and other angles."""
    items, linked, keys = library()["assets"], cast(pr), []
    # The services want a picture, so a take without anybody and anything known still gets the main character.
    pictures = [("lead", x, picture_of(pr, "lead", x)) for x in looks(pr, t, "lead")]
    if pr.get("opening") and t["scenes"][0]["id"] == pr["project"]["scenes"][0]["id"]:
        pictures.append(("opening", None, pr["opening"]["file"]))
    room = pr["assets"].get("draft:" + t["id"], {}).get("room") if solo(t["id"]) else None
    if room:
        pictures.append(("room", None, room))
    for s in t["scenes"]:
        here = linked[s["id"]]
        pictures += [(k, look(pr, k, s), picture_of(pr, k, look(pr, k, s))) for k in here["people"]]
        if here["place"]:
            pictures.append((here["place"], None, items[here["place"]].get("file") if has_picture(items[here["place"]]) else None))
    pictures += [(k, None, items[k]["file"]) for s in t["scenes"] for k in linked[s["id"]]["things"] if has_picture(items[k])]
    once = {}
    for key, wears, file in pictures:
        if file or key == "lead":
            once.setdefault((key, file), (key, wears, file))
    pictures = list(once.values())
    pictures = pictures or [("lead", None, picture_of(pr, "lead", None))]
    # More photos of the people come before other angles of places, because a wrong face is noticed first. "face" stands in place of a look.
    sent, more = {(k, f) for k, _, f in pictures}, {}
    for key in dict.fromkeys(k for k, _, _ in pictures if re.fullmatch(WHO, k)):
        more[key] = [f for f in photos_of(pr, key) if (key, f) not in sent]
    for n in range(MOST_ANGLES):
        pictures += [(key, "face", files[n]) for key, files in more.items() if len(files) > n]
    keys = list(dict.fromkeys(k for k, _, _ in pictures if k in items and not k.startswith("person:")))
    for n in range(MOST_ANGLES - 1):
        pictures += [(key, None, items[key]["more"][n]) for key in keys if len(items[key].get("more", [])) > n]
    return pictures


def references(pr, t):
    """[(number, library key or "lead", look, file)] of the pictures sent along with a take."""
    return [(n,) + x for n, x in enumerate(wanted_pictures(pr, t)[:MOST_PICTURES], 1)]


def picture_count(pr, t):
    """For the page: how many pictures a take uses, and what did not fit."""
    everything, items = wanted_pictures(pr, t), library()["assets"]
    sent, rest = everything[:MOST_PICTURES], everything[MOST_PICTURES:]
    missing = [x for x in dict.fromkeys(x[:2] for x in rest if x[1] != "face") if x not in [y[:2] for y in sent]]

    def called(key, wears):
        name = {"lead": "Main character", "opening": "Picture to start from", "room": "This scene as it was filmed"}.get(key) or items[key]["name"] or "Unnamed"
        return "%s in “%s”" % (name, items[wears]["about"]) if wears in items else name
    return {"used": len(sent), "most": MOST_PICTURES, "missing": [called(*x) for x in missing], "angles": len([x for x in rest if x[:2] not in missing]),
            # Somebody with several outfits in one take, which happens only when the person chose the parts.
            "mixed": [who for who in dict.fromkeys(k for k, _, _ in everything) if len(looks(pr, t, who)) > 1]}


def take_by_id(pr, tid):
    if solo(tid):
        for s in pr["project"]["scenes"]:
            if s["id"] == solo(tid):
                return {"id": tid, "seconds": s["seconds"], "scenes": [s]}
    for t in takes(pr):
        if t["id"] == tid:
            return t
    raise Problem("That part no longer exists.")


def is_animal(text):
    return bool(scenario.ANIMAL.search(text)) and not scenario.HUMAN.search(text) or scenario.is_creature(text)


def same_animal(picture, text, clothes, name):
    """The sentence about an animal that has a picture. Breeds look alike, so a word such as "retriever" gives another dog in every take."""
    if scenario.is_creature(text):
        return ("%s: the creature in %s. It is one and the same creature in every shot, near and far: the same kind, size, head, horns, wings, tail, skin, colors "
                "and markings. Never another creature of that kind. %s%s" % (name, picture, text, " It wears %s." % clothes.strip().rstrip(".") if clothes else ""))
    return ("%s: the animal in %s. It is one and the same animal in every shot, near and far: the same breed, size, face, fur, colors and markings. "
            "Never another animal of that kind. %s%s" % (name, picture, text, " It wears %s." % clothes.strip().rstrip(".") if clothes else ""))


def dressed(picture, text, clothes, person):
    """The sentence about somebody who has a picture. The model copies everything in a picture, also a coat or
    sunglasses, unless it is told plainly not to."""
    if not clothes:
        return "%s: the person in %s, with the same face and hair in every shot. %s" % (person, picture, text)
    return ("%s: the person in %s. Take only the face, the hair and the build from that picture and keep them the same in every shot. "
            "%s In this film they wear other clothes than in the picture: %s. They wear this in every shot unless a shot says otherwise. "
            "It replaces any clothes mentioned before. Do not show the clothes, glasses, hat or jewelry from the picture unless they are named here."
            % (person, picture, without_clothes(text), clothes.strip().rstrip(".")))


def in_outfit(picture, text, clothes, person):
    """The same for somebody whose picture already shows the right clothes."""
    return ("%s: the person in %s, with the same face, hair and clothes in every shot unless a shot says otherwise. %s They wear %s."
            % (person, picture, without_clothes(text), clothes.strip().rstrip(".")))


CLOTHES = re.compile(r"\b(coat|jacket|blazer|parka|sweater|sweatshirt|jumper|cardigan|hoodie|pullover|turtleneck|shirt|t-?shirt|tee|tank top|crop top|blouse|dress|"
                     r"gown|skirt|pants|trousers|jeans|shorts|leggings|sweatpants|bottoms|suit|vest|waistcoat|scarf|hat|cap|beanie|gloves|belt|shoes?|boots?|sneakers|"
                     r"trainers|heels|sandals|socks|slippers|pajamas|pyjamas|nightgown|(?:bath)?robe|uniform|apron|necktie|earrings?|necklace|bracelet|sunglasses|glasses)s?\b", re.I)


def without_clothes(text):
    """A description of somebody without what they wear. The model obeys any coat that is still mentioned, also next to other clothes."""
    kept = []
    for sentence in re.split(r"(?<=[.!?])\s+", text.strip()):
        if re.search(r"\b(wears?|wearing|dressed)\b", sentence, re.I):
            continue
        parts = re.split(r",\s*(?![^()]*\))", sentence.rstrip(".!?"))
        left = []
        for part in parts:
            while CLOTHES.search(part):  # "a man with curly hair in a red coat" keeps his hair
                before = re.match(r"(.*\S)\s+(?:in|with|and|over|under)\s", part, re.I | re.S)
                part = before.group(1) if before else ""
            left.append(part)
        if left == parts:
            kept.append(sentence)
        elif any(left):
            kept.append(", ".join(x for x in left if x) + ".")
    return " ".join(kept)


LOOKS = re.compile(r"\b(hair|haired|hairline|hairstyle|blonde?|brunette|redhead|ginger|curls?|curly|bald|balding|ponytail|braids?|bangs|bob|beard|bearded|stubble|moustache|mustache|"
                   r"clean-shaven|face|faced|features|eyes?|eyed|eyebrows?|under-eye|gaze|nose|lips|cheeks?|cheekbones|jaw|jawline|skin|complexion|freckles?|freckled|wrinkles|build|physique)\b", re.I)
SIZE = re.compile(r"\b(?:tall|short|slim|slender|stocky|petite|lean|chubby)(?:,| and)?\s+(?=(?:[\w-]+ )?(?:woman|man|girl|boy|person|lady|guy)\b)", re.I)
AGE = re.compile(r"\s+(?:in|of) (?:(?:her|his|their|about|around) )(?:(?:early|mid|late)[ -])?[a-z-]*(?:teens|twent|thirt|fort|fift|sixt|sevent|eight|ninet)[a-z-]*", re.I)


def without_looks(text):
    """A description of somebody without face, hair, build and age, because their own photos show that. A text that says otherwise,
    such as blonde hair next to a photo with brown hair, makes the model invent a new face in every take."""
    kept = []
    text = re.sub(r",? and wears\b", ". They wear", SIZE.sub("", AGE.sub("", text.strip())))
    for sentence in re.split(r"(?<=[.!?])\s+", text):
        wears, left = re.search(r"\b(wears?|wearing|dressed)\b", sentence, re.I), []
        for n, part in enumerate(re.split(r",\s*", sentence.rstrip(".!?"))):
            if not wears or not CLOTHES.search(part):  # "a short dress" stays
                while LOOKS.search(part):
                    before = re.match(r"(.*\S)\s+(?:with|and|has)\s", part, re.I | re.S)
                    part = before.group(1) if before else ""
            part = re.sub(r"^(?:and|with)\b\s*", "", part) if n and not left else part
            if part.strip():
                left.append(part)
        if left and not re.fullmatch(r"\W*(?:she|he|they|it|her|his)?\W*", " ".join(left), re.I):
            kept.append(", ".join(left) + ".")
    return " ".join(kept)


def from_photos(pictures, who, wears, text, clothes, outfit, person):
    """The sentence about somebody of whom there are real photos. clothes = what they wear here, or None for what the text or the photo says.
    outfit = their main picture is one in these clothes, and not a photo."""
    main, more = pictures[who, wears], pictures.get((who, "face"))
    photos = more or main if outfit else main + (", " + more if " and " in more else " and " + more) if more else main
    known = without_looks(without_clothes(text) if clothes else text)
    out = ("%s: a real person, shown in %s. Only %s the face, the hair color, the hair length, the age and the build. Keep them exactly the same in "
           "every shot, near and far, from the front and from the side. It must be recognizably this person. Do not make them younger, older or prettier."
           % (person, photos, "these photos decide" if photos.count("@") > 1 else "this photo decides"))
    out += " " + known if known else ""
    if outfit:
        return out + " They wear %s, exactly as in %s, in every shot unless a shot says otherwise." % (clothes.strip().rstrip("."), main)
    if clothes:
        out += " They wear %s, in every shot unless a shot says otherwise." % clothes.strip().rstrip(".")
    elif not re.search(r"\b(wears?|wearing|dressed)\b", known, re.I):
        return out + " They wear the clothes of %s." % main
    return out + " Do not show the clothes, glasses, jewelry or background of the photos unless they are named here."


def in_several(pr, who, wearing, pictures, text, person):
    """Somebody who changes clothes within one take. Each picture is tied to its shots, here and again in the shots."""
    sentences = ["%s: one and the same person in every shot, with the same face and hair, who changes clothes between shots. %s" % (person, without_clothes(text))]
    if photos_of(pr, who):
        faces = pictures.get((who, "face")) or " and ".join(pictures[who, x] for x in wearing if (who, x) in pictures)
        sentences = ["%s: one and the same real person in every shot, who changes clothes between shots.%s It must be recognizably this person. %s" % (
            person, " Only %s decides the face, the hair, the age and the build." % faces if faces else "", without_looks(without_clothes(text)))]
    for wears, shots in wearing.items():
        sentences.append("In %s they wear only this: %s." % (
            "shot %d" % shots[0] if len(shots) == 1 else "shots %s and %d" % (", ".join(map(str, shots[:-1])), shots[-1]), clothes_in(pr, who, wears, pictures)))
    return " ".join(sentences) + " Never mix these clothes. They change only at a cut."


def clothes_in(pr, who, wears, pictures):
    picture = pictures.get((who, wears))
    text = library()["assets"][wears]["about"] if wears and wears != "avatar" else "" if wears else pr["project"]["clothes"].get(who, "")
    text = text.strip().rstrip(".")
    if not picture:
        return text or "their usual clothes"
    if text and wears is None and not worn(pr, who):
        return "%s, and not the clothes from %s, which shows the face" % (text, picture)
    return "%s, exactly as in %s" % (text, picture) if text else "the clothes in %s" % picture


def main_character(pr, pictures, wears=None):
    p = pr["project"]
    if photos_of(pr, "lead") and ("lead", wears) in pictures:
        outfit = library()["assets"][wears] if wears and wears != "avatar" else worn(pr, "lead") if wears is None else None
        return from_photos(pictures, "lead", wears, p["character"], outfit["about"] if wears and outfit else None if wears else p["clothes"].get("lead"), bool(outfit), "Main character")
    if wears and wears != "avatar":
        return in_outfit("@image_1", p["character"], library()["assets"][wears]["about"], "Main character")
    if wears is None and worn(pr, "lead"):
        return in_outfit("@image_1", p["character"], p["clothes"]["lead"], "Main character")
    if wears is None and p["clothes"].get("lead"):
        return dressed("@image_1", p["character"], p["clothes"]["lead"], "Main character")
    if pr.get("lead") and p["character"].strip() != pr.get("lead_text", p["character"]).strip():  # described anew for this video
        return ("Main character: the person in @image_1, with the same face and hair in every shot. " + p["character"].strip().rstrip(".")
                + ". The clothes and accessories are the ones described here, in every shot unless one says otherwise. "
                  "Do not show the clothes, glasses, hat or jewelry from the picture unless they are named here.")
    return "Main character: the person in @image_1, with the same face, hair and clothes in every shot. " + p["character"]


def actors(pr):
    """{name in small letters: who} of everybody the directions for acting can be about."""
    words, items = "\n".join(s["title"] + "\n" + s["prompt"] for s in pr["project"]["scenes"]), library()["assets"]
    out = {n.title(): None for n in scenario.speakers(words)}
    out.update({f["name"]: None for f in pr.get("found", []) if f.get("name")})
    out.update({items[k]["name"]: k for c in cast(pr).values() for k in c["people"] if items[k].get("name")})
    out.update({n: "lead" for n in lead_names(pr) + ["Main character"]})
    return {n.lower(): (n, who) for n, who in out.items()}


def acting(pr, t, words):
    """The directions for the people of this take, for its order. The director's note itself is never sent to a video model."""
    told = (pr.get("direct") or {}).get("acting", "").strip()
    if not told:
        return []
    known, linked, lines = actors(pr), cast(pr), []
    for line in (x.strip(" -•*") for x in told.split("\n")):
        name = line.partition(":")[0].strip().lower()
        if ":" in line and name in known:
            who = known[name][1]
            if not scenario.mentions(name, words) and not (who and any(who in linked[s["id"]]["present"] for s in t["scenes"])):
                continue
        if line:
            lines.append("- " + line)
    return ["Acting, only for faces, voices, pauses and body language. It adds no spoken words and changes nothing about how anybody looks:"] + lines if lines else []


def take_prompt(pr, t):
    p, at, shots = pr["project"], 0, []
    items, linked = library()["assets"], cast(pr)
    numbers = {}
    for n, key, wears, _ in references(pr, t):
        # A person is found by what they wear, a place or a thing only by its key.
        numbers.setdefault((key, wears) if re.fullmatch(WHO, key) else key, []).append("@image_%d" % n)
    for who in ["lead"] + [k for s in t["scenes"] for k in linked[s["id"]]["people"]]:
        for wears in looks(pr, t, who):  # the avatar can serve two looks, one of them only in words, and is sent once
            same = [n for n, key, _, file in references(pr, t) if key == who and file == picture_of(pr, who, wears)]
            if same:
                numbers.setdefault((who, wears), ["@image_%d" % same[0]])
    pictures = {key: " and ".join([", ".join(x[:-1]), x[-1]] if len(x) > 1 else x) for key, x in numbers.items()}
    everybody = list(dict.fromkeys(["lead"] + [k for s in t["scenes"] for k in linked[s["id"]]["people"]]))
    wearing = {who: looks(pr, t, who) for who in everybody}
    called = {who: "The main character" if who == "lead" else items[who]["name"] or "Somebody" for who in everybody}
    for n, s in enumerate(t["scenes"], 1):
        place = linked[s["id"]]["place"]
        where = ", in %s (%s)" % (items[place]["name"] or "the place", pictures[place]) if place in pictures else ""
        if n > 1 and not place and pr.get("grouped") and s["id"] in roots(pr):
            where = told_place(pr, t, n) if state.get("places_told") else ", in the same room as Shot 1"
        where += "".join(", with %s (%s)" % (items[k]["name"] or "the thing", pictures[k]) for k in linked[s["id"]]["things"] if k in pictures)
        extra, switched = "", s.get("people", {})
        for who in everybody:
            if who in linked[s["id"]]["present"]:
                if who != "lead" and switched.get(who) and not scenario.mentions(items[who]["name"], s["title"] + "\n" + s["prompt"]):
                    extra += " %s is in this shot too." % called[who]
                if len(wearing[who]) > 1:
                    extra += " %s wears %s." % (called[who], clothes_in(pr, who, look(pr, who, s), pictures))
        extra += "".join(" %s is not seen in this shot." % ("The main character" if who == "lead" else items[who]["name"])
                         for who, here in switched.items() if not here and (wearing["lead"] if who == "lead" else who in items and items[who]["name"]))
        shots.append("Shot %d, %d–%d s%s: %s%s" % (n, at, at + s["seconds"], where, s["prompt"] or s["title"], extra and "\n" + extra.strip()))
        at += s["seconds"]
    joined = "%d shots joined by hard cuts" % len(shots) if len(shots) > 1 else "one shot, no cuts"
    known = []
    if "opening" in pictures:
        known.append("%s is the last moment of the previous episode, and this one goes on from there. Shot 1 begins in the same room, seen from "
                     "the same side, with the same furniture, objects and light, and with the people in the same places, unless Shot 1 says otherwise. "
                     "Faces and clothes follow the descriptions of the people. Shot 1 is moving from its first moment, not a still picture." % pictures["opening"])
    if "room" in pictures:
        known.append("%s shows how this scene looked when it was filmed with the scenes around it. Film it anew in exactly this room, with the same walls, "
                     "furniture, objects and light, and with the people in the same places. Faces and clothes follow the descriptions of the people. "
                     "It is moving from its first moment, not a still picture." % pictures["room"])
    if solo(t["id"]):
        pass
    elif same_place(pr, t) and pr.get("grouped") and state.get("places_told"):
        pairs = [(a, b) for i, b in enumerate(t["scenes"]) for a in t["scenes"][:i] if not elsewhere(pr, a, b)]
        if pairs:
            outdoors = all((spots(pr, a) | spots(pr, b)) and (spots(pr, a) | spots(pr, b)) <= OUTSIDE for a, b in pairs)
            known.append("Shots in the same place show one and the same place: %s, the clothes %sof the people do not change between them. Only the camera angle does. "
                         "Nobody speaks across a cut.%s" % (
                             "the ground, trees, buildings, weather and light" if outdoors else "its walls, windows, furniture, lamps and light, the objects on the table",
                             "" if outdoors else "and the seats ",
                             " The place of Shot 1 is the one in %s in all of its shots, and everybody keeps the place they have there, from left to right." % pictures["opening"] if "opening" in pictures else ""))
    elif same_place(pr, t) and pr.get("grouped"):
        known.append("Shots in the same place show one and the same room: its walls, windows, furniture, lamps and light, the objects on the table, "
                     "the clothes and the seats of the people do not change between them. Only the camera angle does. Nobody speaks across a cut.%s" % (
                         " The room of Shot 1 is the one in %s in all of its shots, and everybody keeps the place they have there, from left to right." % pictures["opening"] if "opening" in pictures else ""))
    elif same_place(pr, t):
        known.append("All shots are moments of one meeting in one and the same place, a little later each time. The room, its walls, windows, furniture, "
                     "lamps and light, the objects on the table, the clothes and the seats of the people are the same in every shot. "
                     "Only the camera angle changes. Nobody speaks across a cut.%s" % (
                         " It is the room in %s in every shot, not only the first: the same walls, windows and furniture, and everybody keeps the place they have there, "
                         "from left to right. A table or counter that the shots mention is the one in %s." % (pictures["opening"], pictures["opening"]) if "opening" in pictures else ""))
    for key in dict.fromkeys(k for s in t["scenes"] for k in linked[s["id"]]["people"] + [linked[s["id"]]["place"]] if k):
        name, about = items[key]["name"] or "The place", items[key]["about"]
        if key.startswith("place:"):
            if key in pictures:
                known.append("%s: the place in %s%s. Keep its layout, furniture and colors in every shot there; only the light "
                             "and the time of day change. %s" % (name, pictures[key], ", which show the same place from different angles" if len(numbers[key]) > 1 else "", about))
        elif len(wearing[key]) > 1:
            known.append(in_several(pr, key, wearing[key], pictures, about, name))
        elif (key, next(iter(wearing[key]))) in pictures:
            wears = next(iter(wearing[key]))
            outfit = worn(pr, key) if wears is None else items.get(wears)
            clothes = outfit["about"] if wears and outfit else None if wears else p["clothes"].get(key)
            known.append(same_animal(pictures[key, wears], about, clothes, name) if state.get("animals_told") and is_animal(about)
                         else from_photos(pictures, key, wears, about, clothes, bool(outfit), name) if photos_of(pr, key)
                         else (in_outfit if outfit else dressed)(pictures[key, wears], about, clothes, name))
        elif about or p["clothes"].get(key):
            wears = next(iter(wearing[key]))
            clothes = p["clothes"].get(key) if wears is None else items[wears]["about"] if wears in items else None
            known.append("%s: %s" % (name, "%s They wear %s." % (without_clothes(about), clothes.strip().rstrip(".")) if clothes else about))
    for key in dict.fromkeys(k for s in t["scenes"] for k in linked[s["id"]]["things"]):
        name, about, owner = items[key]["name"] or "The thing", items[key]["about"], items[key].get("owner")
        whose = "" if owner not in items else " It belongs to %s." % (
            "the main character" if owner == pr.get("lead") else items[owner]["name"] or "somebody")
        if key in pictures:
            known.append("%s: the object in %s%s. Wherever it is seen it is this same object, with exactly this shape, size, color, "
                         "material and lettering.%s %s" % (name, pictures[key], ", which show it from different angles" if len(numbers[key]) > 1 else "",
                                                           whose, about))
        elif about:
            known.append("%s: %s%s" % (name, about, whose))
    words = "\n".join(s["title"] + "\n" + s["prompt"] for s in t["scenes"])
    known += ["%s is the main character." % n for n in lead_names(pr) if scenario.mentions(n, words)]
    # Scenarios often put a name before each spoken line. Older texts say it in the sentence.
    speakers = {x.lower() for s in t["scenes"] for x in scenario.SPEAKER.findall(s["prompt"])}
    if speakers:
        known.append("The name before a quote is who says it. \"Her\", \"Him\", \"She\" and \"He\" are the main character.")
        if speakers & {"voiceover", "voice over", "vo", "v.o."}:
            known.append("Voiceover is the main character's inner voice, heard over the picture. Nobody's lips move while it is heard.")
    spoken = "the lines that follow a speaker's name" if speakers else "the dialogue written in quotes"
    return "\n".join([
        "A %d-second %s film sequence, %s." % (at, p["aspect"], joined),
        in_several(pr, "lead", wearing["lead"], pictures, p["character"], "Main character") if len(wearing["lead"]) > 1
        else main_character(pr, pictures, *wearing["lead"]) if wearing["lead"] else "The main character is not seen in this film.%s"
        % (" The person in @image_1 is the main character." if ("lead", None) in pictures else ""),
    ] + known + shots + acting(pr, t, words) + ["Look: " + p["look"],
                         "Audio: natural sound, and only %s. No subtitles, no captions, no on-screen text." % spoken])


def best_file(pr, t):
    """The 1080p version if it belongs to the current draft, else the draft."""
    a = pr["assets"]
    final, draft = a.get("final:" + t["id"], {}), a.get("draft:" + t["id"], {})
    best = final if final.get("file") and final.get("made_from") == signature(pr, "final:" + t["id"]) else draft
    return dict(best, file=shown(pr, best.get("file")), skipped=cut_of(pr, best.get("file"))["sound"])


def cut_of(pr, name):
    """What is left out at the start of a filmed file. The file itself is never changed: pr["cuts"] holds
    {its name: {"start": where the picture starts, "sound": where the sound starts, "file": the copy without the opening}}."""
    return pr.get("cuts", {}).get(name) or {"start": 0, "sound": 0, "file": None}


def shown(pr, name):
    return cut_of(pr, name)["file"] or name


def heard_from(pr, name):
    """Names what is heard in a take. It changes when the start is cut, and retime() can then move the subtitles."""
    skipped = cut_of(pr, name)["sound"]
    return "%s@%.3f" % (name, skipped) if skipped else name


def same_place(pr, t):
    """This take holds scenes of one place that are shown apart."""
    return any(s["id"] in roots(pr) for s in t["scenes"])


def in_one_piece(pr):
    """The video is one take, just as it was filmed, so there is nothing to join."""
    return len(takes(pr)) == 1 and pr.get("edit") is None and not pr.get("recap")


def scene_pieces(pr):
    """{scene id: {"n", "take", "from", "to"}}: where each scene is, in seconds of the filmed take."""
    at = {}
    for n, t in enumerate(takes(pr), 1):
        cuts, seconds = pr.get("scene_cuts", {}).get(pr["assets"].get("draft:" + t["id"], {}).get("file"), {}), 0
        for s in t["scenes"]:
            end = seconds + s["seconds"]
            # The model does not cut at exactly the second it was asked to, so where_cuts() looked for the real moments.
            at[s["id"]] = {"n": n, "take": t, "from": cuts.get(str(seconds), seconds), "to": cuts.get(str(end), end)}
            seconds = end
    return at


def pieces(pr):
    """The filmed parts in the order of the story. That is one piece for each take, unless scenes were filmed together that have
    others between them."""
    at, out = scene_pieces(pr), []
    for s in pr["project"]["scenes"]:
        x = dict(at[s["id"]], scene=s, titles=[s["title"]])
        if out and out[-1]["n"] == x["n"] and out[-1]["to"] == x["from"]:
            out[-1]["to"] = x["to"]
            out[-1]["titles"].append(s["title"])
        else:
            out.append(x)
    return out


def lengths_of(pr):
    return [x["seconds"] for x in timeline(pr)]


def heard_in(pr, x):
    """heard_from() for a piece of a take."""
    if not x["file"] or (x.get("planned") and not x["start"] and x["seconds"] == x["planned"]):
        return heard_from(pr, x["file"])
    skipped = min(x["start"] + x["seconds"], cut_of(pr, x["file"])["sound"]) if x.get("planned") and not x["start"] else 0
    return "%s#%.2f-%.2f%s" % (x["file"], x["start"], x["start"] + x["seconds"], "@%.3f" % skipped if skipped else "")


def finished(pr):
    """The whole video that subtitles and the cover are made from: the joined film,
    or the only take. "sound" stays the same when a draft is remade in 1080p,
    so that the subtitles are kept."""
    parts = takes(pr)
    if in_one_piece(pr):
        a = best_file(pr, parts[0])
        sound = [heard_from(pr, pr["assets"].get("draft:" + parts[0]["id"], {}).get("file"))]
    else:
        a = pr["assets"].get("film", {})
        sound = a.get("drafts") or [a.get("file")]
    return {"file": a["file"], "sound": sound} if a.get("file") and a.get("mode") == mode() else None


def signature(pr, key):
    """Fingerprint of everything a result was made from, to spot outdated ones."""
    p, a = pr.get("project"), pr["assets"]
    kind, _, tid = key.partition(":")
    if kind == "character":
        parts = [p["aspect"], p["look"], p["character"]]
    elif kind == "draft":
        t = take_by_id(pr, tid)
        # An extra take is not outdated when the person chooses another model for the next one.
        parts = [] if solo(tid) or take_model(pr, t) == "kling" else [take_model(pr, t)]
        parts += [take_prompt(pr, t)] + [f for _, _, _, f in references(pr, t)]
    elif kind == "person":
        parts = [a[key].get("about")]
    elif kind == "outfit":
        parts = [a[key]["about"], a[key]["base"]]
    elif kind == "final":
        parts = [a.get("draft:" + tid, {}).get("file")]
    elif kind == "ending":
        parts = [ending_source(pr), ending_text(pr), ENDING_SECONDS] + ([letters_of(pr)] if letters_of(pr) != "modern" else [])
    elif kind in ("subtitles", "cover"):
        parts = [finished(pr), pr.get("lines") if kind == "subtitles" else pr.get("cover")]
        if kind == "subtitles" and p["caption"].strip():
            parts.append(p["caption"])
        if letters_of(pr) != "modern":
            parts.append({"letters": letters_of(pr)})
    elif pr.get("edit") is not None or pr.get("recap"):
        parts = [p["aspect"], "edit"]
        for x in timeline(pr):
            over = x.get("over")
            parts.append([[y["file"], y["start"], y["seconds"]] for y in [shown_piece(x)] + ([shown_piece(over)] if over else [])] + ([over["at"]] if over else []))
    else:
        parts = [p["aspect"]] + [[t["seconds"], best_file(pr, t).get("file")] for t in takes(pr)]
        if any(same_place(pr, t) for t in takes(pr)):
            parts.append([[x["n"], x["from"], x["to"]] for x in pieces(pr)])
    return hashlib.sha256(json.dumps([mode()] + parts).encode()).hexdigest()[:16]


def view(pr):
    with lock:
        posting = post_view(pr)
        ids = {t["id"] for t in takes(pr)} | {"solo" + s["id"] for s in pr["project"]["scenes"]}
        assets = {}
        for key, a in pr["assets"].items():
            tid = key.partition(":")[2]
            if tid and tid not in ids:
                continue
            assets[key] = {k: a.get(k) for k in ("status", "error", "file", "mode", "own", "quality", "progress", "ideas", "model")}
            if tid:
                assets[key]["file"], assets[key]["cut"] = shown(pr, a.get("file")), {k: cut_of(pr, a.get("file"))[k] for k in ("start", "sound")}
            assets[key]["outdated"] = bool(a.get("file")) and not a.get("own") and signature(pr, key) not in (a.get("made_from"), a.get("accepted"))
            assets[key]["versions"] = versions(pr, key)
            assets[key]["expires"], assets[key]["again"] = a.get("expires"), bool(a.get("draft_id"))
        projects = [{"id": x["id"], "title": x["project"]["title"], "series": x["series"], "film": bool(x["assets"].get("film", {}).get("file")), "done": bool(finished(x)), "published": x.get("published", []), "removed": x.get("removed"),
                     "busy": any(a.get("status") == "working" for a in x["assets"].values())} for x in state["projects"]]
        done = finished(pr)
        if done:
            done = {"file": done["file"], "seconds": seconds_of(done["file"]), "heard": pr.get("heard") == done["sound"]}
        items = [dict({k: a.get(k) for k in ("name", "about", "status", "error", "file", "mode", "own", "only", "owner")}, key=key, more=a.get("more", []),
                      stale=bool(a.get("made_from")) and not a.get("own") and a["made_from"] != signature(library(), key))
                 for key, a in shelf(pr).items()]
        people = ["lead"] + list(dict.fromkeys(k for c in cast(pr).values() for k in c["people"]))
        used = {who: {s.get("wears", {}).get(who) for s in pr["project"]["scenes"]} for who in people}
        wardrobe = {who: {"avatar": avatar(pr, who), "used": pr["outfits"][who] if worn(pr, who) else None, "undecided": undecided(pr, who),
                          "outfits": [dict({k: a.get(k) for k in ("about", "status", "error", "file", "ok", "hidden")}, key=key, ready=has_picture(a), scenes=key in used[who],
                                           now=same_clothes(a["about"], pr["project"]["clothes"].get(who, "")))
                                      for key, a in outfits(pr, who, used[who]).items()]} for who in people}
        return {"direct": pr.get("direct"), "last_note": last_note(pr), "opening": pr.get("opening") and dict(pr["opening"], recap=(pr.get("recap") or {}).get("asked", 0)), "wardrobe": wardrobe, "library": items, "most_angles": MOST_ANGLES, "all_series": [dict(x, ending=x.get("ending", ENDING)) for x in state["series"]],
                "ending": dict({"use": "series", "text": ""}, **pr.get("ending", {})), "ending_text": ending_text(pr),
                "series": pr["series"],
                "lead": pr.get("lead") if pr.get("lead") in library()["assets"] else "", "questions": questions(pr),
                "cast": cast(pr), "changes": changes(pr) if pr["project"]["split"] == "auto" else {}, "pictures": {t["id"]: picture_count(pr, t) for t in takes(pr) + [take_by_id(pr, "solo" + s["id"]) for s in pr["project"]["scenes"]]}, "finished": done, "lines": pr.get("lines") or [], "cover": pr.get("cover") or clean_cover({"at": 1}),
                "post": clean_post(pr.get("post", {})), "old_post": "old_post" in pr,
                "post_limits": dict(finish.POST_LIMITS, hashtags=finish.INSTAGRAM_HASHTAGS),
                "claude": bool(read_key("anthropic")), "posting": posting,
                "apis": [dict(a, id=n, saved=bool(read_key(n)), video=n in SERVICES) for n, a in APIS.items()],
                "id": pr["id"], "rev": pr["rev"], "projects": projects, "project": pr["project"], "starts": pr["starts"], "roots": roots(pr), "apart": pr.get("apart", []), "assets": assets,
                "why_not": {t["id"]: {s["id"]: {"why": why_not(pr, t, s), "who": clash(pr, t, s)} for s in pr["project"]["scenes"] if s not in t["scenes"]} for t in takes(pr)},
                "edited": pr.get("edit") is not None, "footage": footage(pr, True),
                "timeline": [dict(shown_piece(x), raw=x.get("file"), over=shown_piece(x["over"]) if x.get("over") else None, scenes=scenes_in(pr, x)) for x in timeline(pr)], "mode": mode(),
                "prices": dict(SERVICES[service()]["prices"], draft=MODELS[model_of(pr)]["draft"]), "service": service(),
                "models": [dict({k: v for k, v in m.items() if k != "picture"}, id=n, ready=mode() == "practice" or n == "kling" or bool(read_key("fal"))) for n, m in MODELS.items()],
                "keys": [n for n in SERVICES if read_key(n)], "longest": longest(pr), "longest_scene": LONGEST_TAKE}


# ---------- posting to YouTube and Instagram ----------

PARCELS = DATA / "posting"  # copies of what is being uploaded, because the originals can be made again meanwhile
accounts = {}  # (place, series) -> Account; see account()


PLACE_NAMES = {"youtube": "YouTube", "instagram": "Instagram"}
ACCOUNTS = {"youtube": youtube.Account, "instagram": instagram.Account}


def account(series, where):
    """Each series posts to its own account. The sign-in of the first one, state["home"], is in data/key-youtube, those of the others
    in data/key-youtube-<series>."""
    with lock:
        if (where, series) not in accounts:
            name = where if series == state["home"] else "%s-%s" % (where, series)
            accounts[where, series] = ACCOUNTS[where](lambda: read_key(name), lambda text: write_key(name, text),
                                                      lambda: [(x["title"], account(x["id"], where)) for x in state["series"] if x["id"] != series])
        return accounts[where, series]


looking = {}  # id of a video on YouTube -> when the app last asked about it


def postable(pr):
    """The finished versions of a video, the best one for a post first: [{"file", "name", "height"}]."""
    video, out = finished(pr), []
    if not video or mode() != "real":
        return out
    for key, name in (("ending", "With the end screen"), ("subtitles", "With subtitles")):
        a = pr["assets"].get(key, {})
        if a.get("file") and a.get("mode") == "real" and a.get("status") == "ready" and signature(pr, key) in (a.get("made_from"), a.get("accepted")):
            if key == "ending" and not ending_text(pr):
                continue
            out.append({"file": a["file"], "name": name + (" and subtitles" if key == "ending" and ending_source(pr) != video["file"] else "")})
    out.append({"file": video["file"], "name": "Only the video"})
    return [dict(x, height=min(video_size(x["file"]))) for x in out if (MEDIA / x["file"]).is_file()]


@functools.lru_cache(maxsize=2000)
def video_size(name):  # a file never changes under the same name
    return picture_size(MEDIA / name)


def post_view(pr):
    out = {}
    for where in PLACE_NAMES:
        mine = account(pr["series"], where)
        job = pr.get(where, {}).get("job")
        out[where] = dict(mine.shown(), posts=pr.get(where, {}).get("posts", []),
                          job=job and {k: job.get(k) for k in ("status", "error", "sent", "size", "step")}, others=[{"series": name, "channel": o.shown()["channel"]} for name, o in mine.others() if o.shown()["connected"]])
    return dict(out, privacy=state.get("youtube_privacy", "private"), files=postable(pr))


def start_post(pr, where, body):
    """Starts the upload that the person asked for. Nothing else in the app calls this."""
    with lock:
        y, texts = pr.setdefault(where, {}), clean_post(pr.get("post", {}))
        old = y.get("job")
        if old and old["status"] == "working":
            raise Problem("This video is being uploaded already.")
        if not account(pr["series"], where).shown()["connected"]:
            raise Problem("Connect %s first." % PLACE_NAMES[where])
        if body.get("file") not in [x["file"] for x in postable(pr)]:
            raise Problem("This version was made again meanwhile. Look at the new one, then post it.")
        if any(x["file"] == body["file"] and not x.get("gone") for x in y.get("posts", [])) and not body.get("again"):
            raise Problem("This version is on %s already." % PLACE_NAMES[where])
        privacy = body.get("privacy") if where == "youtube" else "public"
        if privacy not in youtube.PRIVACY:
            raise Problem("Choose who can see it.")
        if where == "youtube":
            made = youtube.video_body(texts["title"], texts["description"], texts["tags"], privacy)
            title = made["snippet"]["title"]
            if not title:
                raise Problem("Write a YouTube title first.")
            if len(title) > finish.POST_LIMITS["title"] or len(made["snippet"]["description"]) > finish.POST_LIMITS["description"]:
                raise Problem("The title or the description is too long for YouTube.")
        else:
            made = texts["instagram"].strip()
            title = made.splitlines()[0][:100] if made else ""
            if not made:
                raise Problem("Write the Instagram caption first.")
            if len(made) > finish.POST_LIMITS["instagram"]:
                raise Problem("The caption is too long for Instagram.")
        cover = pr["assets"].get("cover", {})
        if old and old["file"] == body["file"] and old["body"] == made and old.get("address") and "processing failed" not in str(old.get("error")) and (PARCELS / old["video"]).is_file():
            y["job"] = dict(old, status="working", error=None)  # goes on where it stopped
        else:
            PARCELS.mkdir(exist_ok=True)
            parcel = "%s-%s-%d" % (where, pr["id"], time.time() * 1000)
            shutil.copyfile(MEDIA / body["file"], PARCELS / (parcel + ".mp4"))
            if cover.get("file") and cover.get("mode") == "real" and (MEDIA / cover["file"]).is_file():
                shutil.copyfile(MEDIA / cover["file"], PARCELS / (parcel + ".jpg"))
            before = old and ({k: old.get(k) for k in ("address", "size", "file", "privacy", "video", "title", "body", "began")} if old.get("address") else old.get("before"))
            if old and old.get("video") and not (before and before["video"] == old["video"]):
                drop_parcel(old["video"])
            y["job"] = {"status": "working", "error": None, "file": body["file"], "video": parcel + ".mp4", "body": made, "sent": 0, "began": int(time.time()),
                        "size": (PARCELS / (parcel + ".mp4")).stat().st_size, "title": title, "privacy": privacy, "before": before}
        if where == "youtube":
            state["youtube_privacy"] = privacy
        save_state()
    pool.submit(upload, pr, where)


def drop_parcel(name):
    for ending in (".mp4", ".jpg"):
        (PARCELS / name).with_suffix(ending).unlink(missing_ok=True)


def posted(pr, where, job, item):
    """Writes down that a video is on the channel or the profile now."""
    has_cover = where == "youtube" and (PARCELS / job["video"]).with_suffix(".jpg").is_file()
    with lock:
        y = pr[where]
        y.setdefault("posts", []).append({"id": item["id"], "link": item.get("link") or "", "file": job["file"], "title": job["title"], "at": int(time.time()),
                                          "privacy": job["privacy"], "cover": "waiting" if has_cover else None, "picture": job["video"][:-4] + ".jpg"})
        if job["privacy"] == "public":
            pr["published"] = sorted(set(pr.get("published", [])) | {where})
        save_state()
    if has_cover:
        (PARCELS / job["video"]).unlink(missing_ok=True)
    else:
        drop_parcel(job["video"])


def arrived_before(pr, where, before):
    """An earlier upload stopped halfway. If it did get through after all, this returns what is there, so that it is not posted twice."""
    try:
        if where == "youtube":
            video, _ = youtube.arrived(account(pr["series"], where), before["address"], before["size"])
            return video if video and video.get("id") else None
        if instagram.state_of(account(pr["series"], where), before["address"]).get("status_code") == "PUBLISHED":
            return instagram.find(account(pr["series"], where), "", before["body"], before["began"])
    except youtube.Refused as e:
        if e.lost or e.gone or e.blocked:
            raise
    return None  # the unfinished upload was thrown away


def for_instagram(source, cover, target):
    """A copy the way Instagram wants it. Instagram takes a cover picture only from a public web address, but it can show a moment
    of the video as the cover. So the cover becomes the last tenth of a second. Returns that moment in milliseconds, or None without a cover."""
    info = subprocess.run([ffmpeg_path(), "-hide_banner", "-i", str(source)], stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace").stderr
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", info)
    if not m:
        raise Problem("The app could not read the video.")
    length = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    sound = ["-c:a", "aac", "-b:a", "128k", "-ar", 48000] if has_audio(source) else []
    if not cover.is_file():
        ffmpeg("-i", source, "-map", "0:v:0", "-map", "0:a:0?", "-c:v", "copy", *sound, "-movflags", "+faststart", target)
        return None
    rate = re.search(r"([\d.]+) fps", info)
    rate, (w, h) = float(rate.group(1)) if rate else 24, picture_size(source)
    rate = min(60, max(24, rate))
    picture = 3 / rate
    ffmpeg("-i", source, "-loop", 1, "-framerate", rate, "-t", "%.4f" % picture, "-i", cover, "-filter_complex",
           "[0:v]fps=%s,setsar=1,format=yuv420p[a];[1:v]scale=%d:%d,setsar=1,format=yuv420p[b];[a][b]concat=n=2:v=1[v]" % (rate, w, h)
           + (";[0:a]apad[s]" if sound else ""), "-map", "[v]", *(["-map", "[s]"] + sound if sound else []), "-t", "%.3f" % (length + picture),
           "-c:v", "libx264", "-preset", "fast", "-crf", 17, "-g", int(rate * 2), "-force_key_frames", "%.3f" % length, "-movflags", "+faststart", target)
    return int((length + picture / 2) * 1000)


def deliver(pr, where, job):
    """Takes a video to its platform and returns {"id", "link"} of the post."""
    mine, video, told = account(pr["series"], where), PARCELS / job["video"], lambda n: job.update(sent=n)

    def note(**news):
        with lock:
            job.update(news)
            save_state()
    if where == "youtube":
        if not job.get("address"):
            note(address=youtube.begin_upload(mine, job["body"], job["size"]))
        return youtube.send(mine, job["address"], video, told)
    if not job.get("made"):
        note(step="Getting it ready…")
        new = video.with_suffix(".new.mp4")
        moment = for_instagram(video, video.with_suffix(".jpg"), new)
        new.replace(video)
        note(made=True, moment=moment, size=video.stat().st_size, step=None)
    for left in (2, 1, 0):  # nothing can be seen on Instagram before publish(), so a video can be announced and sent again
        if not job.get("address"):
            note(address=instagram.begin(mine, job["body"], job["moment"] or 0), sent=0)
        try:
            now = instagram.send(mine, job["address"], video, told)
            break
        except youtube.Refused as e:
            print("Instagram, sending:", e)
            if not left or not (e.unprocessed or e.code == 410):
                if e.unprocessed:
                    note(address=None)
                raise
            note(address=None, sent=0)
    media = ""
    if now != "PUBLISHED":
        note(step="Publishing…")
        media = instagram.publish(mine, job["address"])
    return instagram.find(mine, media, job["body"], job["began"])


def upload(pr, where):
    job, there = pr[where]["job"], None
    try:
        before = job.get("before")
        if before:
            there = arrived_before(pr, where, before)
            if there:
                posted(pr, where, before, there)
                drop_parcel(job["video"])
                raise Problem("The earlier upload did reach %s, so the app did not send the video again. You find it above." % PLACE_NAMES[where])
            with lock:
                job["before"] = None
            drop_parcel(before["video"])
        posted(pr, where, job, deliver(pr, where, job))
        with lock:
            pr[where]["job"] = None
            save_state()
    except Exception as e:
        if not isinstance(e, (Problem, youtube.Refused)):
            traceback.print_exc()
        with lock:
            job.update(status="failed", error=str(e) or type(e).__name__, step=None)
            if there:
                pr[where]["job"] = {"status": "failed", "error": str(e), "file": None, "body": None}
            elif isinstance(e, youtube.Refused) and e.code in (404, 410):
                job["address"] = None  # the unfinished upload is gone, so the next try starts anew
            save_state()
        return
    if where == "youtube":
        look_at_youtube(pr)


def look_at_youtube(pr):
    """Asks YouTube who can see the posted videos now, and sends the cover once the video is ready for it."""
    for x in list(pr.get("youtube", {}).get("posts", [])):
        with lock:
            if x.get("gone") or time.time() - looking.get(x["id"], 0) < 60 or (x["privacy"] == "public" and x.get("cover") != "waiting"):
                continue
            looking[x["id"]] = time.time() + (3600 if x.get("cover") == "waiting" else 0)  # one worker for each cover
        try:
            for wait in [2, 5, 10, 20] + [30] * 60:
                now = youtube.look(account(pr["series"], "youtube"), x["id"])
                with lock:
                    if now is None and time.time() - x["at"] > 600:
                        x["gone"] = True
                    elif now:
                        if now["privacy"] in youtube.PRIVACY:
                            x["privacy"] = now["privacy"]
                        if now["privacy"] == "public":
                            pr["published"] = sorted(set(pr.get("published", [])) | {"youtube"})
                    save_state()
                if x.get("cover") != "waiting" or x.get("gone"):
                    break
                if now and now["processing"] in ("succeeded", "failed", "terminated"):
                    send_cover(pr, x)
                    break
                time.sleep(wait / (20 if youtube.STAND_IN else 1))
        except youtube.Refused as e:
            print("YouTube:", e)
        except Exception:
            traceback.print_exc()
        finally:
            looking[x["id"]] = time.time()


def send_cover(pr, x):
    picture = PARCELS / x["picture"]
    try:
        youtube.set_cover(account(pr["series"], "youtube"), x["id"], picture.read_bytes())
        result = "sent"
    except youtube.Refused as e:
        if e.lost or e.gone:
            raise  # it stays "waiting", and the app tries again when the video is opened
        result = "YouTube did not take the cover. %s" % ("It accepts own covers only from channels confirmed with a phone number." if e.code == 403 else e)
    except OSError:
        result = "The cover picture was not there any more."
    with lock:
        x["cover"] = result
        save_state()
    picture.unlink(missing_ok=True)


def after_restart(pr):
    for where in PLACE_NAMES:
        job = pr.get(where, {}).get("job")
        if job and job["status"] == "working":
            job.update(status="failed", step=None, error="The app was closed during the upload. Press the button again, and it goes on where it stopped.")


# ---------- the video services ----------

def call(name, url, body=None, tries=1):
    """One request to a service. Raises Problem with a plain explanation."""
    title = SERVICES[name]["name"]
    if urllib.parse.urlsplit(url).netloc != urllib.parse.urlsplit(KLING if name == "kling" else FAL).netloc:
        raise Problem("%s answered with an unexpected address." % title)
    data = json.dumps(body).encode() if body is not None else None
    scheme = "Bearer " if name == "kling" else "Key "
    for attempt in range(tries):
        req = urllib.request.Request(url, data=data, headers={
            "Authorization": scheme + read_key(name), "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                answer, status = json.loads(r.read()), 200
        except urllib.error.HTTPError as e:
            raw, status = e.read().decode("utf-8", "replace"), e.code
            try:
                answer = json.loads(raw)
            except ValueError:
                answer = {"message": raw[:400]}
        except (urllib.error.URLError, OSError, ValueError) as e:
            if attempt + 1 == tries:
                raise Problem("Could not reach %s: %s" % (title, e))
            time.sleep(3)
            continue
        if not isinstance(answer, dict):
            answer = {"message": str(answer)[:400]}
        code = answer.get("code") if name == "kling" else 0
        if status == 200 and not code:
            return answer
        busy = code in (1302, 1303) or (status == 429 and name == "fal")
        if (busy or status >= 500) and attempt + 1 < tries:
            time.sleep(5)
            continue
        detail = str(answer.get("message") or answer.get("detail") or answer)[:400]
        if code == 1103:
            raise Problem("Kling says this account cannot use this model through its API. Kling 4.5 Preview is open "
                          "to selected developers only for now. You can switch to fal.ai in “API settings”.", 403)
        if code in (1100, 1101, 1102) or (name == "fal" and status in (402, 403)):
            raise Problem("%s refused the request. The account may be out of credit. %s" % (title, detail), 402)
        if status == 401:
            raise Problem("%s did not accept the key. Check it and paste it again." % title, 401)
        if busy:
            raise Problem("%s is already making as many videos as your account allows. Try again soon." % title, 429)
        raise Problem("%s answered with error %s: %s" % (title, code or status, detail), status if status != 200 else 422)


def write_key(name, key):
    if not key:
        return key_file(name).unlink(missing_ok=True)
    new = key_file(name).with_suffix(".new")
    new.unlink(missing_ok=True)
    with os.fdopen(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        f.write(key)
    new.replace(key_file(name))


def check_key(name):
    """Says in words whether the saved key works, without ordering anything."""
    if name == "fal":
        return "Key saved, but not checked. Making the main character will show whether it works."
    now = int(time.time() * 1000)
    try:
        # Kling's usage report is free to ask for.
        r = call(name, KLING + "/account/costs?start_time=%d&end_time=%d" % (now - 30 * 86400000, now), tries=2)
    except Problem as e:
        if e.code == 401:
            raise
        return "Key saved, but the check did not finish, so I can't say whether it works. %s" % e
    packs = [p for p in (r.get("data") or {}).get("resource_pack_subscribe_infos") or [] if p.get("status") == "online"]
    credit = ("Active packs: " + ", ".join("%s (%s units left)" % (p.get("resource_pack_name"), p.get("remaining_quantity"))
                                           for p in packs) + "." if packs else
              "It has no active prepaid pack. Kling does not report a cash balance here.")
    return ("Kling accepts this key. %s Kling has no free way to ask whether the account may use 4.5 Preview, "
            "so only a draft can show that." % credit)


def change_key(name, key, remove):
    """Saves, checks or removes the key of one of the APIS. Returns what the check found, in words."""
    if name not in APIS:
        raise Problem("The app has no connection to that service.")
    if key and not re.fullmatch(r"[\x21-\x7e]{10,2000}", key):
        raise Problem("That does not look like a key.")
    if remove:
        write_key(name, "")
        return "Key removed."
    before = read_key(name)
    if key:
        write_key(name, key)
    elif not before:
        raise Problem("Paste a key first.")
    try:
        if name == "anthropic":
            finish.check_claude_key(read_key(name))
            note = "Anthropic accepts this key."
        else:
            note = check_key(name)
    except Problem as e:
        if not key or key == before:
            raise
        write_key(name, before)
        if e.code != 401:
            raise
        raise Problem("%s does not accept this key, so I did not save it. Copy the whole key again, or create a new one."
                      % APIS[name]["name"])
    with lock:
        if name in SERVICES and not read_key(service()):  # the first key for video also starts using it
            state["service"] = name
            save_state()
    return note


def other_model(model, job):
    """The order for a take with one of the other MODELS. Their own rewriting of the text is off, because it can change what people say."""
    m = MODELS[model]
    body = {"prompt": re.sub(r"@image_(\d+)", lambda x: m["picture"] % x.group(1), job["prompt"]),
            "duration": max(m["shortest"], job["seconds"]), "aspect_ratio": job["aspect"], "resolution": m["size"]}
    pictures = ["data:image/jpeg;base64," + x for x in job["images"]]
    if model == "h3":
        body.update(resolution="768P", reference_image_urls=pictures, prompt_expansion_mode="disabled")
    elif model == "happywan":
        body.update(reference_image_urls=pictures, audio=True)
    elif model == "ltx":
        body.update(image_url=pictures[0], duration=body["duration"] + body["duration"] % m["step"], generate_audio=True)
    elif model == "wan":
        body.update(reference_image_urls=pictures, enable_prompt_expansion=False, audio=True)
    else:
        body.update(image_urls=pictures, duration=str(body["duration"]), generate_audio=True)
    return body


def submit(name, kind, job):
    """Orders one picture or video. Returns what is needed to ask for it later."""
    if name == "fal":
        model = {"character": PICTURE_MODEL, "outfit": OUTFIT_MODEL, "draft": DRAFT_MODEL, "final": FINAL_MODEL}[kind]
        other = job.get("model", "kling")
        if kind == "draft" and other != "kling":
            r = call(name, FAL + "/" + MODELS[other]["id"], other_model(other, job))
            return {"service": name, "status": r["status_url"], "response": r["response_url"]}
        body = {
            "character": lambda: {"prompt": job["prompt"], "output_format": "jpeg",
                                  "image_size": {"width": job["size"][0], "height": job["size"][1]}},
            "outfit": lambda: {"prompt": job["prompt"], "output_format": "jpeg", "resolution": "2K", "aspect_ratio": job["aspect"],
                               "image_urls": ["data:image/jpeg;base64," + x for x in job["images"]]},
            "draft": lambda: {"prompt": job["prompt"], "duration": job["seconds"], "resolution": "480p",
                              "aspect_ratio": job["aspect"],
                              "image_urls": ["data:image/jpeg;base64," + x for x in job["images"]]},
            "final": lambda: {"draft_id": job["draft_id"]},
        }[kind]()
        r = call(name, FAL + "/" + model, body)
        return {"service": name, "status": r["status_url"], "response": r["response_url"]}

    prompt = {"type": "prompt", "text": job.get("prompt")}
    pictures = [{"type": "refer_image", "id": "image_%d" % n, "url": x} for n, x in enumerate(job.get("images", []), 1)]
    if kind in ("character", "outfit"):
        path, body = "/image-generation/kling-4.0", {"contents": [prompt] + pictures, "settings": {
            "result_type": "single", "n": 1, "resolution": "2k", "aspect_ratio": job["aspect"]}}
    elif kind == "draft":
        path, body = "/image-to-video/kling-4.5-preview", {
            "contents": [prompt] + pictures,
            "settings": {"resolution": "480p", "aspect_ratio": job["aspect"], "duration": job["seconds"]}}
    else:
        path, body = "/draft-to-video/kling-4.5-preview", {
            "draft_id": job["draft_id"], "settings": {"resolution": "1080p"}}
    try:
        r = order(KLING + path, body)
    except Problem as e:
        # Kling's page allows Base64 but does not say whether it wants the data: prefix.
        # A refused order costs nothing, so try the other spelling once.
        if kind not in ("draft", "outfit") or e.code != 400:
            raise
        for picture in body["contents"][1:]:
            picture["url"] = "data:image/jpeg;base64," + picture["url"]
        r = order(KLING + path, body)
    return {"service": name, "task": str(r["data"]["id"])}


def order(url, body):
    """Kling limits how many videos an account makes at once, so wait for a turn."""
    deadline = time.time() + 3 * 60 * 60
    while True:
        try:
            return call("kling", url, body)
        except Problem as e:
            if e.code != 429 or time.time() > deadline:
                raise
        time.sleep(0.3 if TESTING else 20)


def check(pending):
    """None while it is being made, then {"url", "draft_id", "expires"}."""
    name = pending["service"]
    if name == "fal":
        s = call(name, pending["status"], tries=20)
        if s.get("status") != "COMPLETED":
            return None
        if s.get("error"):
            raise Problem("The model could not make this: %s" % s["error"], 422)
        r = call(name, pending["response"], tries=5)
        media = r["video"] if "video" in r else r["images"][0]
        return {"url": media["url"], "draft_id": r.get("draft_id"), "expires": r.get("draft_expires_at")}
    r = call(name, KLING + "/tasks?task_ids=" + urllib.parse.quote(pending["task"], safe=""), tries=20)
    task = (r.get("data") or [{}])[0]
    if task.get("status") == "failed":
        raise Problem("The model could not make this: %s" % (task.get("message") or "no reason given"), 422)
    if task.get("status") != "succeeded":
        return None
    out = task["outputs"][0]
    return {"url": out["url"], "draft_id": out.get("id"), "expires": out.get("expires_at")}


def run(pr, key, name, job):
    """Order once, remember the order, then wait. A restart or a second try
    after a lost connection picks up the same order, so it is paid for once."""
    with lock:
        pending = pr["assets"][key].get("pending")
    if not pending:
        kind = key.partition(":")[0]
        pending = submit(name, job.get("kind") or ("character" if kind == "person" else kind), job)
        with lock:
            pr["assets"][key]["pending"] = pending
            save_state()
    deadline = time.time() + 60 * 60
    try:
        while time.time() < deadline:
            result = check(pending)
            if result:
                return dict(result, service=pending["service"])
            time.sleep(0.2 if TESTING else 5)
    except Problem as e:
        if e.code in (400, 404, 410, 422):  # finished without a result, so a new try must be a new order
            with lock:
                pr["assets"][key].pop("pending", None)
        raise
    raise Problem("This is taking more than an hour. Press the button again to keep waiting for it.")


def download(url, target):
    if urllib.parse.urlsplit(url).scheme != "https" and not TESTING:
        raise Problem("The video service gave an unsafe download address.")
    tmp = target.with_suffix(".part")
    for attempt in range(4):
        try:
            with urllib.request.urlopen(url, timeout=120) as r, open(tmp, "wb") as f:
                shutil.copyfileobj(r, f)
            tmp.replace(target)
            return
        except (urllib.error.URLError, OSError) as e:
            if attempt == 3:
                raise Problem("The result was made but could not be downloaded: %s" % e)
            time.sleep(2)


def as_base64(path):
    return base64.b64encode(path.read_bytes()).decode()


# ---------- making things ----------

def ffmpeg_path():
    found = os.environ.get("FFMPEG") or shutil.which("ffmpeg")
    if not found:
        try:
            import imageio_ffmpeg
            found = imageio_ffmpeg.get_ffmpeg_exe()
        except ImportError:
            raise Problem("ffmpeg is missing. Start the app with start.command, which installs it.")
    return found


def ffmpeg(*args):
    with encoding:
        r = subprocess.run([ffmpeg_path(), "-hide_banner", "-loglevel", "error", "-y"] + [str(a) for a in args],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True)
    if r.returncode:
        raise Problem("ffmpeg failed: " + r.stderr.strip()[-400:])


def has_audio(path):
    r = subprocess.run([ffmpeg_path(), "-hide_banner", "-i", str(path)],
                       stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace")
    return bool(re.search(r"Stream #.*Audio:", r.stderr))


lengths = {}


def seconds_of(name):
    """Length of a video in the media folder."""
    if name not in lengths:
        r = subprocess.run([ffmpeg_path(), "-hide_banner", "-i", str(MEDIA / name)],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace")
        m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", r.stderr)
        lengths[name] = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3)) if m else 0
    return lengths[name]


def still(name, at, target, width=None):
    """One frame of a video, as a picture."""
    ffmpeg("-ss", max(0, min(at, seconds_of(name) - 0.2)), "-i", MEDIA / name, "-frames:v", 1,
           *(["-vf", "scale=%d:-2" % width] if width else []), target)


def practice_video(name, size, seconds, target):
    hue = int(hashlib.md5(name.encode()).hexdigest(), 16) % 360
    ffmpeg("-f", "lavfi", "-i", "testsrc2=s=%dx%d:r=24:d=%d,hue=h=%d:s=0.6" % (size + (seconds, hue)),
           "-f", "lavfi", "-i", "sine=f=%d:d=%d,volume=0.1" % (220 + hue, seconds),
           "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", target)


def frame_size(pr, short):
    w, h = SHAPES[pr["project"]["aspect"]]
    k = short / min(w, h)
    return tuple(int(round(n * k / 2)) * 2 for n in (w, h))


def keep_picture(url, target):
    """Services return different sizes and formats; keep one plain JPG of the shape we need."""
    raw = target.with_suffix(".raw")
    download(url, raw)
    try:
        ffmpeg("-i", raw, "-frames:v", 1, "-vf", "scale='min(1536,iw)':-2", "-q:v", 2, target)
    finally:
        raw.unlink()


def portrait(owner, key, target, about, look, aspect):
    w, h = SHAPES[aspect]
    size = tuple(int(round(n * 720 / min(w, h) / 2)) * 2 for n in (w, h))
    if mode() == "practice":
        return ffmpeg("-f", "lavfi", "-i", "testsrc2=s=%dx%d,hue=s=0.3" % size, "-frames:v", 1, target)
    result = run(owner, key, service(), {
        "prompt": ("A creature that plays in a film, as real as a photo: its whole body with everything that belongs to it, such as horns, wings and tail, turned a "
                   "little to the side, its face towards the camera, plain background, no people, no text. %s\nLook: %s" if scenario.is_creature(about) else
                   "Photo of an animal that plays in a film: its whole body, standing, turned a little to the side, its face towards the camera, "
                   "plain background, no people, no text. %s\nLook: %s" if is_animal(about) else
                   "Portrait of a film character, waist up, facing the camera, plain background, no text. %s\nLook: %s")
                  % (about, look), "aspect": aspect, "size": size})
    keep_picture(result["url"], target)


def forget_lead(pr):
    """The video has a new main character, so the page asks again whether they stay."""
    for k in ("lead", "lead_names", "lead_text"):
        pr.pop(k, None)


def make_character(pr, key, target):
    with lock:
        p = dict(pr["project"])
    portrait(pr, key, target, p["character"], p["look"], p["aspect"])
    with lock:
        forget_lead(pr)


def make_person(owner, key, target):
    with lock:
        item = dict(owner["assets"][key])
    portrait(owner, key, target, item["about"], item.get("look") or "", "9:16")


def make_outfit(owner, key, target):
    """The person of an avatar in other clothes. It always starts from the avatar itself, never from another outfit,
    so the face can't drift away step by step."""
    with lock:
        item = dict(owner["assets"][key])
    if mode() == "practice":
        return ffmpeg("-i", MEDIA / item["base"], "-frames:v", 1, "-vf", "hue=h=120", target)
    result = run(owner, key, service(), {"images": [as_base64(MEDIA / item["base"])], "aspect": "9:16", "prompt":
        "A new photo of the person in the attached picture (@image_1), dressed differently. It must be recognizably the same person: "
        "keep the face exactly as it is, with the same features, proportions, age, skin and eye color, and keep the same hair color, "
        "hairstyle and build. Do not beautify or change the face.\n"
        "They now wear: %s.\n"
        "Show only these clothes. Leave out all clothes, glasses, hats and jewelry of the attached picture unless they are named here. "
        "Eyes are visible unless glasses are named.\n"
        "Framing: one person, from the head to the knees, standing and facing the camera, relaxed, plain light background, soft even "
        "light, the same photographic style as the attached picture. No text." % item["about"].strip().rstrip(".")})
    keep_picture(result["url"], target)


# fal.ai says that it puts the reference pictures together into the first picture of the video. The model then films on from
# there, so it is told to leave them with a cut, which cut_opening() finds. This is not part of take_prompt(), because
# it is no reason to call earlier drafts outdated.
OPENING = ("\nOpening: the very first picture holds the reference pictures side by side. They are material for you, not part of the film. "
           "Their layout has nothing to do with how the film looks. Leave them after a quarter of a second with a hard cut straight into Shot 1, where the action is already under way. Do not zoom, "
           "slide or morph out of them, and never show them, their backgrounds, their borders or a black background again. "
           "Nobody speaks before Shot 1 begins.")
# The layout of that first picture can stay for the whole take: two pictures above each other, each with its own scene. So every model
# is told to fill the frame with one picture, and find_halves() looks at what came back.
FRAMING = ("\nFraming: every moment is one single picture from one camera, and it fills the whole frame. Never a split screen: no two pictures above or "
           "beside each other, no inset picture, no panels, no collage, no borders, no black bars. People who talk to each other are seen together in "
           "the same picture, or the film cuts from one full picture to the next full picture.")
LATEST_START = 8  # seconds that can be cut from the start of a take


def first_word(path):
    """When somebody starts to speak in the first seconds, or None."""
    if mode() == "practice" or not has_audio(path):
        return None
    model = finish.get_speech_model(DATA / "models", lambda text: None)
    with tempfile.TemporaryDirectory() as folder:
        ffmpeg("-i", path, "-t", LATEST_START + 2, "-ac", 1, "-ar", 16000, Path(folder) / "sound.wav")
        lines = finish.listen(Path(folder) / "sound.wav", model)
    return lines[0]["start"] if lines else None


def without_opening(name, start, sound):
    """A copy of a take that starts later. If the sound has to start before the picture, the first picture waits for it."""
    copy = "cut-%s-%d.mp4" % (name.rsplit(".", 1)[0], time.time() * 1000)
    # Half a picture earlier, so that rounding can't lose the first one.
    chain = "[0:v]trim=start=%.3f,setpts=PTS-STARTPTS,tpad=start_mode=clone:start_duration=%.3f[v]" % (max(0, start - 0.02), start - sound)
    audio = has_audio(MEDIA / name)
    if audio:
        chain += ";[0:a]atrim=start=%.3f,asetpts=PTS-STARTPTS,afade=t=in:d=0.03[a]" % sound
    ffmpeg("-i", MEDIA / name, "-filter_complex", chain, "-map", "[v]", *(["-map", "[a]", "-c:a", "aac", "-b:a", "192k"] if audio else []),
           "-c:v", "libx264", "-preset", "fast", "-crf", 17, "-pix_fmt", "yuv420p", "-movflags", "+faststart", MEDIA / copy)
    return {"start": round(start, 3), "sound": round(sound, 3), "file": copy}


def find_cut(name, pictures, start=None):
    """The cut for a take: from the given second, or from where the reference pictures are gone. It never cuts off speech."""
    if start is None:
        try:
            start = finish.find_action(ffmpeg_path(), MEDIA / name, [MEDIA / p for p in pictures if (MEDIA / p).is_file()])
        except ImportError as e:
            raise finish.missing(e)
        if start is None:
            raise Problem("The pictures stay for more than four seconds. Set the start yourself, or film this again.")
    if not start:
        return None
    word = first_word(MEDIA / name)
    return without_opening(name, start, start if word is None else max(0, min(start, word - 0.25)))


def cut_opening(pr, tid, start):
    """Cuts the start of a filmed part, and of its 1080p version. start = seconds, 0 for the whole take, None to find it."""
    with lock:
        t = take_by_id(pr, tid)
        draft, final = pr["assets"].get("draft:" + t["id"], {}), pr["assets"].get("final:" + t["id"], {})
        if "working" in (draft.get("status"), final.get("status")):
            raise Problem("Wait until this part is finished.")
        if not draft.get("file") or draft.get("mode") != mode():
            raise Problem("Film a draft of this part first.")
        names = [draft["file"]] + ([final["file"]] if final.get("file") and final.get("made_from") == signature(pr, "final:" + t["id"]) else [])
        pictures = [pr["assets"].get("character", {}).get("file")] + [
            f for a in library()["assets"].values() if a["series"] == pr["series"] for f in [a.get("file")] + a.get("more", [])]
        before = finished(pr)
    if start is not None:
        start = number(start, 0, min(LATEST_START, seconds_of(names[0]) - 1))
    cut = find_cut(names[0], [p for p in pictures if p], start)
    if not cut and start is None:
        raise Problem("This part starts with the action already.")
    cuts = {name: cut and (cut if name == names[0] else without_opening(name, cut["start"], cut["sound"])) for name in names}
    with lock:
        for name, new in cuts.items():
            old = pr.setdefault("cuts", {}).pop(name, None)
            if new:
                pr["cuts"][name] = new
            if old:
                (MEDIA / old["file"]).unlink(missing_ok=True)
        if in_one_piece(pr):  # a longer film moves when its parts are joined again
            follow(pr, before, finished(pr))
        join_again(pr)
        save_state()


def retime(at, before, after, lengths):
    """Where a moment of a film is after the starts of its parts were cut in another way."""
    def skipped(x):
        return float((x.split("@") + ["0"])[1])
    old = new = 0
    for n, (a, b, length) in enumerate(zip(before, after, lengths), 1):
        if n == len(before) or at < old + length - skipped(a):
            return round(max(new, at - old + skipped(a) - skipped(b) + new), 2)
        old, new = old + length - skipped(a), new + length - skipped(b)
    return at


def same_takes(before, after):
    return before != after and all(before) and all(after) and [x.split("@")[0] for x in before] == [x.split("@")[0] for x in after]


def moved_lines(pr, lines, before, after):
    lengths = lengths_of(pr) + [0] * len(before)
    return clean_lines(dict(x, start=retime(x["start"], before, after, lengths), end=retime(x["end"], before, after, lengths)) for x in lines)


def follow(pr, before, after):
    """Keeps the subtitles and the moment of the cover in place when the finished video got other starts."""
    if not before or not after or not same_takes(before["sound"], after["sound"]):
        return
    if "cover" in pr:
        pr["cover"]["at"] = retime(pr["cover"]["at"], before["sound"], after["sound"], lengths_of(pr))
    if pr.get("heard") == before["sound"]:
        remember_lines(pr)
        pr["lines"], pr["heard"] = moved_lines(pr, pr["lines"], before["sound"], after["sound"]), after["sound"]
    pr["rev"] += 1  # so that the page shows the new times


def near_cut(name, at, near):
    """The second of the hard cut that is at most so near to a moment of a video, or None."""
    begin = max(0, at - near)
    r = subprocess.run([ffmpeg_path(), "-hide_banner", "-loglevel", "error", "-ss", "%.3f" % begin, "-i", str(MEDIA / name), "-t", "%.3f" % (at + near - begin), "-an",
                        "-vf", "select='gte(scene,0)',metadata=print:file=-", "-f", "null", "-"], stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace")
    found = [(float(b), float(a)) for a, b in re.findall(r"pts_time:([\d.]+)\s+lavfi\.scene_score=([\d.]+)", r.stdout)]
    usual = sorted(x for x, _ in found)[len(found) // 2] if found else 0
    score, when = max(found, default=(0, 0))
    return round(begin + when, 3) if score > max(0.1, 5 * usual) else None


def where_cuts(name, scenes):
    """{planned second: real second} for the cuts between the scenes of a take. Looks for the picture that differs most from the one
    before it, near the planned moment. If there is none, takes the quietest moment, so that no word is cut."""
    out, at = {}, 0
    for s in scenes[:-1]:
        at += s["seconds"]
        near = min(1.5, s["seconds"] / 2 - 0.2)
        cut = near_cut(name, at, near)
        if cut:
            out[str(at)] = cut
            continue
        near, step = min(near, 0.8), 800
        r = subprocess.run([ffmpeg_path(), "-hide_banner", "-loglevel", "error", "-ss", "%.3f" % (at - near), "-i", str(MEDIA / name), "-t", "%.3f" % (2 * near), "-vn",
                            "-ac", "1", "-ar", "8000", "-f", "s16le", "-"], stdin=subprocess.DEVNULL, capture_output=True)
        sound = array.array("h", r.stdout[:len(r.stdout) // 2 * 2])
        loud = [(sum(x * x for x in sound[i:i + 2 * step]) // 10 ** 6, abs(i + step - near * 8000), i) for i in range(0, len(sound) - 2 * step, step)]
        if loud:
            out[str(at)] = round(at - near + (min(loud)[2] + step) / 8000, 3)
    return out


def room_of(pr, sid):
    """A picture of a scene from the take it was filmed in, so that its extra take shows the same room."""
    t = next(t for t in takes(pr) if sid in [s["id"] for s in t["scenes"]])
    a = pr["assets"].get("draft:" + t["id"], {})
    if len(t["scenes"]) == 1 or not a.get("file") or a.get("mode") != mode() or sid not in scene_times(pr, t["id"]):
        return None
    name = "room-%s-%d.jpg" % (pr["id"], time.time() * 1000)
    still(a["file"], max(scene_times(pr, t["id"])[sid][0], cut_of(pr, a["file"])["start"]) + 0.4, MEDIA / name)
    return name


def first_picture(pr, key, prompt, pictures, aspect):
    """The picture that a film begins with, for a model that takes only this one. It is made from the pictures of the people and the place,
    and is kept until the film is there, so that a second try does not pay for it again."""
    a = pr["assets"][key]
    made = a.get("still") or {}
    if made.get("of") != a.get("next_made_from") or not (MEDIA / made.get("file", "-")).is_file():
        result = run(pr, key, "fal", {"kind": "outfit", "images": [as_base64(MEDIA / f) for f in pictures], "aspect": aspect, "prompt":
            "One photorealistic film still: the first moment of Shot 1 of the film described below, with everybody who is in Shot 1 and nobody else. "
            "It must be recognizably the same people, places and things as in the attached pictures. A single picture that fills the frame: not a collage, "
            "no borders, no text. Nobody is speaking yet.\n\n" + re.sub(r"@image_(\d+)", r"image \1", prompt)})
        name = "still-%s-%d.jpg" % (pr["id"], time.time() * 1000)
        keep_picture(result["url"], MEDIA / name)
        with lock:
            a.pop("pending", None)  # the next order is the film
            a["still"] = made = {"file": name, "of": a.get("next_made_from")}
            save_state()
    return made["file"]


def look_for_halves(name):
    """Remembers the seconds in which a take shows two pictures in one frame, so that the page can say so."""
    try:
        found = finish.find_halves(ffmpeg_path(), MEDIA / name)
    except Exception as e:  # the take is there, and only the hint is missing
        return print("%s was not looked at: %s" % (name, e))
    with lock:
        state.setdefault("halves", {})[name] = found


def look_at_old_drafts():
    with lock:
        names = [v["file"] for pr in state["projects"] for k, a in pr["assets"].items() if k.startswith("draft:") for v in [a] + a.get("versions", [])
                 if v.get("file") and v.get("mode") == "real" and v["file"] not in state.get("halves", {})]
    for name in names:
        if (MEDIA / name).is_file():
            look_for_halves(name)
    if names:
        with lock:
            save_state()


def in_halves(name, begin, end):
    """Whether most of this piece of a take shows two pictures in one frame."""
    return sum(max(0, min(end, b) - max(begin, a)) for a, b in state.get("halves", {}).get(name, [])) > (end - begin) / 2


def without_pictures(pr, t):
    """take_prompt() for a model that sees only the first picture of the film: the shots, and who is who in words."""
    whole = re.sub(r"(?:,? exactly as in|,? as in|, with the clothes in) @image_\d+", "", take_prompt(pr, t))
    lines = re.sub(r" ?\(@image_[^)]*\)", "", whole).split("\n")
    at = next(n for n, x in enumerate(lines) if x.startswith("Shot 1, "))
    items, linked = library()["assets"], cast(pr)
    who = [("Main character", pr["project"]["character"])] if any("lead" in linked[s["id"]]["present"] for s in t["scenes"]) else []
    who += [(items[k]["name"] or "Somebody", items[k]["about"]) for k in dict.fromkeys(k for s in t["scenes"] for k in linked[s["id"]]["people"])]
    begin = lines[0] + "\nThe attached picture is the first moment of Shot 1. Keep its people, faces, hair, clothes and room."
    end = "\n" + "\n".join(lines[at:])
    about = "".join("\n%s: %s" % (name, without_clothes(text)) for name, text in who if text.strip())
    most = 5000 - len(FRAMING)  # make_draft() adds it
    if len(begin + end) > most:
        raise Problem("The text of this take is too long for this model. Shorten it, or choose another model.")
    return begin + (about if len(begin + about + end) <= most else "") + end


def make_draft(pr, key, target):
    with lock:
        t = take_by_id(pr, key.partition(":")[2])
        seconds, prompt, aspect = t["seconds"], take_prompt(pr, t), pr["project"]["aspect"]
        hero, size = pr["assets"].get("character", {}), frame_size(pr, 480)
        # After a restart the pending request may be older than the current storyboard.
        seconds = pr["assets"][key].setdefault("next_seconds", seconds)
        shown = [s["id"] for s in t["scenes"]] if seconds == t["seconds"] else None
        together = shown and same_place(pr, t) and [dict(s) for s in t["scenes"]]
        pictures = [f for _, _, _, f in references(pr, t)]
        model = pr["assets"][key].setdefault("next_model", take_model(pr, t))
        room = pr["assets"][key].get("room") if solo(t["id"]) else None
        short = without_pictures(pr, t) if MODELS[model].get("still") else None
    if not hero.get("file") or (hero.get("mode") != mode() and not hero.get("own")):
        raise Problem("Make or add the main character first, so that every scene shows the same person.")
    if mode() == "practice":
        practice_video(key, size, seconds, target)
        if together:
            with lock:
                pr.setdefault("scene_cuts", {})[target.name] = where_cuts(target.name, together)
        return dict({"draft_id": "practice"} if model == "kling" else {}, seconds=seconds, scenes=shown, model=model)
    if MODELS[model].get("still"):
        first = room or first_picture(pr, key, prompt, pictures, aspect)
        prompt, pictures = short, [first]
    # Only Kling opens a take with the reference pictures side by side.
    result = run(pr, key, service() if model == "kling" else "fal", {
        "model": model, "prompt": prompt + FRAMING + (OPENING if model == "kling" else ""), "images": [as_base64(MEDIA / f) for f in pictures],
                                      "seconds": seconds, "aspect": aspect})
    download(result["url"], target)
    look_for_halves(target.name)
    if together:
        with lock:
            pr.setdefault("scene_cuts", {})[target.name] = where_cuts(target.name, together)
    try:
        # The picture to start from, or the one of the room, may fill the first shot, so it can't show where the reference pictures end.
        moments = [(pr.get("opening") or {}).get("file"), room]
        cut = find_cut(target.name, [f for f in pictures if f not in moments]) if model == "kling" and (DATA / "models" / finish.SPEECH_MODEL).is_dir() else None
        if cut:
            with lock:
                pr.setdefault("cuts", {})[target.name] = cut
    except Exception as e:  # the whole take is there, and the page has a button for this
        print("The opening pictures of %s were not cut: %s" % (target.name, e))
    sharp = MODELS[model].get("sharp")
    return {"draft_id": sharp and result["draft_id"], "expires": sharp and result["expires"], "seconds": seconds, "scenes": shown,
            "service": result["service"], "model": model}


def make_final(pr, key, target):
    with lock:
        draft = dict(pr["assets"].get("draft:" + key.partition(":")[2], {}))
        size = frame_size(pr, 1080)
    if draft.get("file") and draft.get("model", "kling") != "kling":
        raise Problem("Only drafts from Kling can be remade in 1080p.")
    if draft.get("file") and not draft.get("draft_id"):
        raise Problem("This draft is from before the app kept versions, so it can't be remade in 1080p.")
    if not draft.get("draft_id") or draft.get("mode") != mode():
        raise Problem("Film a draft of this part first.")
    if mode() == "practice":
        practice_video(key.replace("final", "draft"), size, draft["seconds"], target)
        return {"seconds": draft["seconds"]}
    if draft.get("expires") and draft["expires"] < time.time() * 1000:
        raise Problem("The video service turns a draft into 1080p only for a limited time, and that is over for this one.")
    # Only the service that filmed the draft can turn it into 1080p.
    if not read_key(draft["service"]):
        raise Problem("This draft was made with %s. Add that key again, or make a new draft."
                      % SERVICES[draft["service"]]["name"])
    result = run(pr, key, draft["service"], {"draft_id": draft["draft_id"]})
    download(result["url"], target)
    cut = cut_of(pr, draft["file"])
    if cut["file"]:
        try:
            cut = without_opening(target.name, cut["start"], cut["sound"])
            with lock:
                pr["cuts"][target.name] = cut
        except Exception as e:  # it is paid for, so keep it as it is
            print("The start of %s was not cut: %s" % (target.name, e))
    return {"seconds": draft["seconds"]}


def make_film(pr, key, target):
    with lock:
        parts = [(x, shown_piece(x), shown_piece(x["over"]) if x.get("over") else None) for x in timeline(pr)]
        drafts = [heard_in(pr, x) for x, _, _ in parts]
        # Film from other videos is as sharp as it is, so it does not decide the size.
        filmed = [f for x, f, _ in parts if x["take"]] or [f for _, f, _ in parts]
        sharp = all(f.get("sharp") for f in filmed)
        w, h = frame_size(pr, 1080 if sharp else 720)
        numbers = {t["id"]: n for n, t in enumerate(takes(pr), 1)}
    if not parts:
        raise Problem("Add a scene first.")
    inputs, chain, joined, total, count = [], [], "", 0, 0
    for i, (x, f, over) in enumerate(parts):
        n = numbers.get(x["take"])
        if not x["file"]:
            raise Problem("Part %d is not filmed yet." % n if n else "“%s” is not filmed yet." % x["name"])
        if not f["ready"] or (over and not over["ready"]):
            raise Problem("The film of “%s” is gone. Take that piece out." % (x if not f["ready"] else over)["name"])
        if x.get("filmed") != x.get("planned"):
            raise Problem("Part %d is now %d seconds but was filmed as %d. Film it again." % (n, x["planned"], x["filmed"]))
        begin, d = f["start"], f["seconds"]
        if d < 0.2:
            raise Problem("“%s” starts so late that nothing is left of it. Let it start earlier." % x["name"])
        total += d
        path = MEDIA / f["file"]
        inputs += (["-ss", "%.3f" % begin] if begin else []) + ["-i", path]
        source, cover = count, None
        count += 1
        if over:
            cover = (over["at"], min(d, over["at"] + over["seconds"]))
            cover = cover if cover[1] - cover[0] >= 0.2 else None
        # A take can come back a few frames short, so hold the last frame, then cut exactly.
        fill = "fps=24,scale=%d:%d:force_original_aspect_ratio=increase,crop=%d:%d,setsar=1,format=yuv420p" % (w, h, w, h)
        chain.append("[%d:v]%s,tpad=stop_mode=clone:stop_duration=2,trim=duration=%.3f,setpts=PTS-STARTPTS[%s%d]" % (source, fill, d, "u" if cover else "v", i))
        if cover:  # the sound of the piece goes on, and for a while other film is seen
            long = cover[1] - cover[0]
            inputs += ["-ss", "%.3f" % over["start"], "-t", "%.3f" % (long + 0.5), "-i", MEDIA / over["file"]]
            chain.append("[%d:v]%s,tpad=stop_mode=clone:stop_duration=%.3f,trim=duration=%.3f,setpts=PTS-STARTPTS+%.3f/TB[o%d]" % (count, fill, long, long, cover[0], i))
            chain.append("[u%d][o%d]overlay=eof_action=pass:enable='between(t,%.3f,%.3f)',format=yuv420p[v%d]" % (i, i, cover[0] - 0.02, cover[1] - 0.02, i))
            count += 1
        source = "[%d:a]" % source if has_audio(path) else "anullsrc=r=48000:cl=stereo,"
        chain.append("%saresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,apad,atrim=duration=%.3f,"
                     "asetpts=PTS-STARTPTS,afade=t=in:d=0.04,afade=t=out:st=%.2f:d=0.04[a%d]"
                     % (source, d, d - 0.04, i))
        joined += "[v%d][a%d]" % (i, i)
    chain.append("%sconcat=n=%d:v=1:a=1[v][mix];[mix]loudnorm=I=-16:TP=-1.5,aresample=48000[a]" % (joined, len(parts)))
    ffmpeg(*inputs, "-filter_complex", ";".join(chain), "-map", "[v]", "-map", "[a]", "-t", "%.3f" % total,
           "-c:v", "libx264", "-preset", "fast", "-crf", 19, "-c:a", "aac", "-b:a", "192k",
           "-movflags", "+faststart", target)
    return {"quality": "1080p" if sharp else "Draft quality", "drafts": drafts}


def practice_lines(pr):
    """Practice video has no speech, so take the words in quotes from the script."""
    at, lines = 0, []
    for s in pr["project"]["scenes"]:
        said = " ".join(re.findall(r"[\"“]([^\"”]+)[\"”]", s["prompt"]))
        if said:
            lines.append({"start": at + 0.5, "end": at + s["seconds"] - 0.5, "text": said})
        at += s["seconds"]
    return lines


def remember_lines(pr):
    """Keeps corrected subtitles for the day the same version is chosen again."""
    if pr.get("heard"):
        pr["old_lines"] = [x for x in pr.get("old_lines", []) if x["heard"] != pr["heard"]][-19:]
        pr["old_lines"].append({"heard": pr["heard"], "lines": pr["lines"]})


def recall_lines(pr, sound):
    found = next((x for x in pr.get("old_lines", []) if x["heard"] == sound), None)
    lines = found and found["lines"]
    if not found:  # the same takes with other starts
        known = pr.get("old_lines", []) + ([{"heard": pr["heard"], "lines": pr["lines"]}] if pr.get("heard") else [])
        found = next((x for x in reversed(known) if same_takes(x["heard"], sound)), None)
        lines = found and moved_lines(pr, found["lines"], found["heard"], sound)
    if found:
        remember_lines(pr)
        pr["lines"], pr["heard"] = lines, sound
    return bool(found)


def make_subtitles(pr, key, target):
    """Listens to the video if that was not done yet, then draws the lines onto a copy of it."""
    def tell(text):
        pr["assets"][key]["progress"] = text
    with lock:
        video = finished(pr)
        heard = video and (pr.get("heard") == video["sound"] or recall_lines(pr, video["sound"]))
    if not video:
        raise Problem("Finish the video first.")
    source = MEDIA / video["file"]
    with tempfile.TemporaryDirectory() as folder:
        folder = Path(folder)
        if not heard:
            if mode() == "practice":
                lines = practice_lines(pr)
            elif not has_audio(source):
                raise Problem("This video has no sound.")
            else:
                model = finish.get_speech_model(DATA / "models", tell)
                tell("Listening to the video…")
                ffmpeg("-i", source, "-ac", 1, "-ar", 16000, folder / "sound.wav")
                lines = finish.listen(folder / "sound.wav", model)
            if not lines and not pr["project"]["caption"].strip():
                raise Problem("I heard no English speech in this video.")
            with lock:
                remember_lines(pr)
                pr["lines"], pr["heard"] = clean_lines(lines), video["sound"]
        tell("Putting the subtitles on the video…")
        with lock:
            lines, made_from, style = pr["lines"], signature(pr, key), letters_of(pr)
            caption, length = pr["project"]["caption"].strip(), seconds_of(video["file"])
        still(video["file"], 0, folder / "size.png")
        w, h = finish.picture_size(folder / "size.png")
        strip, letters = round(h * (0.2 if h > w else 0.3)) // 2 * 2, round(min(w, h) * 0.066)
        # One see-through picture for each line and one empty one for the pauses, played in turn.
        finish.subtitle_strip("", w, strip, letters, style).save(folder / "none.png")
        play, at = ["ffconcat version 1.0"], 0
        for n, x in enumerate(lines):
            if x["end"] <= x["start"] or not x["text"].strip():
                continue
            finish.subtitle_strip(x["text"], w, strip, letters, style).save(folder / ("%d.png" % n))
            if x["start"] > at:
                play += ["file none.png", "duration %.3f" % (x["start"] - at)]
            play += ["file %d.png" % n, "duration %.3f" % (x["end"] - x["start"])]
            at = x["end"]
        play += ["file none.png", "duration 1", "file none.png"]
        (folder / "play.txt").write_text("\n".join(play), "utf-8")
        # The end caption stands in the middle for the last three seconds.
        finish.subtitle_strip(caption, w, h // 2, round(letters * 1.4), style).save(folder / "caption.png")
        # Above the bottom of a tall video, where Instagram and YouTube put their own buttons and text.
        middle = 0.7 if h > w else 0.84
        ffmpeg("-i", source, "-f", "concat", "-i", folder / "play.txt", "-i", folder / "caption.png", "-filter_complex",
               "[1:v]format=rgba[s];[0:v][s]overlay=0:%d:eof_action=pass[t];"
               "[t][2:v]overlay=0:%d:enable='gte(t,%.2f)',format=yuv420p[v]"
               % (h * middle - strip / 2, h * 0.42 - h // 4, max(0, length - 3)),
               "-map", "[v]", "-map", "0:a?", "-c:v", "libx264", "-preset", "fast", "-crf", 18, "-c:a", "copy",
               "-movflags", "+faststart", target)
    return {"made_from": made_from, "progress": None, "of": video["file"]}


def make_ending(pr, key, target):
    """A copy of the finished video with the end screen after it."""
    with lock:
        name, text, made_from, old = ending_source(pr), ending_text(pr), signature(pr, key), pr["assets"][key].get("file")
        style = letters_of(pr)
        plain = (finished(pr) or {}).get("file")  # its last picture has no subtitles and no end caption
    if not name:
        raise Problem("Finish the video first.")
    if not text:
        raise Problem("Write the text of the end screen first.")
    source, length = MEDIA / name, seconds_of(name)
    r = subprocess.run([ffmpeg_path(), "-hide_banner", "-i", str(source)],
                       stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace")
    rate = re.search(r"([\d.]+) fps", r.stderr)
    rate, sound = rate.group(1) if rate else "24", has_audio(source)
    with tempfile.TemporaryDirectory() as folder:
        folder = Path(folder)
        still(plain, seconds_of(plain), folder / "last.png")
        finish.draw_ending(folder / "last.png", text, folder / "card.png", style)
        ffmpeg("-i", source, "-loop", 1, "-framerate", rate, "-t", ENDING_SECONDS, "-i", folder / "card.png", "-filter_complex",
               "[0:v]fps=%s,setsar=1,format=yuv420p[a];[1:v]fade=in:d=0.4,setsar=1,format=yuv420p[b];[a][b]concat=n=2:v=1[v]" % rate
               + (";[0:a]afade=t=out:st=%.2f:d=0.2,apad[s]" % max(0, length - 0.2) if sound else ""),
               "-map", "[v]", *(["-map", "[s]", "-c:a", "aac", "-b:a", "192k"] if sound else []), "-t", "%.3f" % (length + ENDING_SECONDS),
               "-c:v", "libx264", "-preset", "fast", "-crf", 18, "-movflags", "+faststart", target)
    if old:  # only the previous copy; the video itself is kept
        (MEDIA / old).unlink(missing_ok=True)
    return {"made_from": made_from}


def draw_cover(pr, cover):
    """Drawn at once, because it takes under a second and costs nothing."""
    with lock:
        pr["cover"] = clean_cover(cover)
        save_state()
    with drawing, tempfile.TemporaryDirectory() as folder:
        with lock:  # the newest wish, if several were waiting
            video, cover, made_from = finished(pr), dict(pr["cover"]), signature(pr, "cover")
            old, style = pr["assets"].get("cover", {}), letters_of(pr)
        if not video:
            raise Problem("Finish the video first.")
        if old.get("made_from") == made_from:
            return
        name = "cover-%s-%d.jpg" % (pr["id"], time.time() * 1000)
        still(video["file"], cover["at"], Path(folder) / "still.png")
        finish.draw_cover(Path(folder) / "still.png", cover["text"], cover["place"], frame_size(pr, 1080), MEDIA / name, style)
        with lock:
            pr["assets"]["cover"] = {"status": "ready", "file": name, "made_from": made_from, "mode": mode()}
            save_state()
        if old.get("file"):  # only the previous drawing of the same cover
            (MEDIA / old["file"]).unlink(missing_ok=True)


def story(pr):
    """What Claude gets to read about a finished video: its file, the script and the spoken words."""
    with lock:
        video, p = finished(pr), pr["project"]
        spoken = "\n".join(x["text"] for x in pr.get("lines") or []) if video and pr.get("heard") == video["sound"] else ""
        script = "\n".join([p["title"], p["character"]] + ["%s: %s" % (s["title"], s["prompt"]) for s in p["scenes"]])
    if not video:
        raise Problem("Finish the video first.")
    if not read_key("anthropic"):
        raise Problem("Add your Anthropic key first.")
    return video, script, spoken


def make_ideas(pr, key, target):
    video, script, spoken = story(pr)
    stills, length = [], seconds_of(video["file"])
    with tempfile.TemporaryDirectory() as folder:
        for n in range(12):
            at, f = round(length * (n + 0.5) / 12, 2), Path(folder) / ("%d.jpg" % n)
            still(video["file"], at, f, 400)
            stills.append((at, f.read_bytes()))
    return {"ideas": finish.suggest(read_key("anthropic"), script, spoken, stills)}


def clean_post(post):
    return {k: str(post.get(k) or "")[:2 * limit] for k, limit in finish.POST_LIMITS.items()}


NUMBERED = re.compile(r"^\s*(?:season\s*(\d+)(?:\W{0,4}episode\s*(\d+))?|s(\d+)\s*[,.:]?\s*e(\d+))\b\s*[—–:.,|-]*\s*", re.I)


def numbers_of(title):
    """(season, episode) from the beginning of a name such as "Season 2, Episode 3 — The Walk". The episode can be None."""
    m = NUMBERED.match(title)
    return (int(m[1] or m[3]), int(m[2] or m[4]) if m[2] or m[4] else None) if m else None


def labels(numbers):
    """The long form for a description, the short one for a title."""
    season, episode = numbers
    return ("Season %d" % season, "S%d" % season) if episode is None else ("Season %d, Episode %d" % (season, episode), "S%d E%d" % (season, episode))


def number_title(pr, title, new=True):
    """Once the videos of a series are numbered by season, a new script without a season in its name gets the next number."""
    if numbers_of(title):
        return title
    now, rows = None if new else numbers_of(pr["project"]["title"]), [numbers_of(x["project"]["title"]) for x in state["projects"] if x is not pr and x["series"] == pr["series"] and not x.get("removed")]
    last = max([x for x in rows if x and x[1]], default=None)
    if not last and not (now and now[1]):
        return title
    own = re.match(r"\s*episode\b\s*(\d+)?\s*[—–:.,|-]*\s*", title, re.I)
    season, episode = now if now and now[1] else (last[0], int(own[1]) if own and own[1] else last[1] + 1)
    rest = title[own.end():] if own else title
    return (labels((season, episode))[0] + (" — " + rest if rest else ""))[:120]


def number_post(pr, again=False):
    """Puts the season and the episode from the name of the video into the texts for posting: into both descriptions, on a line of their own
    before the hashtags, and at the end of the YouTube title. If the name changes, they change too. What the person takes out stays out."""
    numbers, post = numbers_of(pr["project"]["title"]), pr.get("post") or {}
    if not numbers or not any(post.values()) or (pr.get("numbered") == list(numbers) and not again):
        return
    old, new, post = labels(pr["numbered"]) if pr.get("numbered") else ("", ""), labels(numbers), dict(post)
    has = lambda text, label: bool(label) and re.search(r"\b%s\b(?!, Episode)" % re.escape(label), text, re.I)
    for k in ("instagram", "description", "title"):
        text, was, label = post.get(k) or "", old[k == "title"], new[k == "title"]
        if not text or has(text, label):
            continue
        if has(text, was):
            text = re.sub(r"\b%s\b(?!, Episode)" % re.escape(was), label, text, flags=re.I)
        elif pr.get("numbered") and not again:
            continue
        elif k == "title":
            text = text.rstrip() + " | " + label
        else:
            body, tags = re.fullmatch(r"(.*?)((?:\s*(?<!\w)#\w+)*\s*)", text, re.S).groups()
            text = body.rstrip() + "\n\n" + label + ("\n\n" + tags.strip() if tags.strip() else "")
        if len(text) <= finish.POST_LIMITS[k]:
            post[k] = text
    pr["post"], pr["numbered"] = post, list(numbers)


def make_post(pr, key, target):
    _, script, spoken = story(pr)
    new = clean_post(finish.write_post(read_key("anthropic"), script, spoken, pr.get("cover", {}).get("text")))
    with lock:
        if any(pr.get("post", {}).values()):
            pr["old_post"] = pr["post"]  # it may hold the person's own words
        pr["post"] = new
        number_post(pr, again=True)


# ---------- the director's note ----------
# pr["direct"] = {"note": what only the person and Claude know, "acting": what the actors show, sent to the video model; see acting(),
# "for": the note that the acting was written for}

def make_acting(pr, key, target):
    with lock:
        note, now = pr["direct"]["note"], pr["direct"].get("acting", "")
        scenes, names = [dict(s) for s in pr["project"]["scenes"]], [n for n, _ in actors(pr).values()]
    told = scenario.acting_with_claude(read_key("anthropic"), note, scenes, names, now)
    with lock:
        if pr.get("direct", {}).get("note") == note and pr["direct"].get("acting", "") == now:  # not if the person wrote something meanwhile
            pr["direct"].update({"acting": told, "for": note})


def direct(pr, body):
    """{"note"}, {"acting"}, or {"again": True} to have the acting written anew."""
    d = pr.setdefault("direct", {"note": "", "acting": "", "for": ""})
    before = d["note"]
    if "note" in body:
        d["note"] = str(body["note"] or "").strip()[:4000]
        if not d["note"]:
            del pr["direct"]
            pr["assets"].pop("acting", None)
            return
    if "acting" in body:
        d.update({"acting": str(body["acting"] or "").strip()[:4000], "for": d["note"]})
    elif read_key("anthropic") and (body.get("again") or d["note"] != before):
        pr["assets"].pop("acting", None)  # the answer to an earlier note is not waited for
        start(pr, "acting", [])


def last_note(pr):
    """The note of the video before this one in the series, which often still holds."""
    row = [x for x in in_list() if x["series"] == pr["series"]]
    return next((x["direct"]["note"] for x in reversed(row[:row.index(pr)] if pr in row else []) if x.get("direct")), "")


# ---------- earlier versions ----------
# A new draft, 1080p take or joined film does not replace the last one: that moves to the asset's "versions".

VERSION = ("file", "seconds", "scenes", "made_from", "accepted", "mode", "draft_id", "expires", "service", "quality", "drafts", "model")


def put_aside(a):
    """Moves the current result to the list of versions."""
    if a.get("file"):
        a.setdefault("versions", []).append({k: a[k] for k in VERSION if a.get(k) is not None})
    for k in VERSION:
        a.pop(k, None)


def bring_back(a, version):
    a["versions"].remove(version)
    put_aside(a)
    a.update(version, status="ready", error=None)


def made_at(name):
    """File names end with the time in milliseconds."""
    return int(re.search(r"(\d+)\.\w+$", name).group(1))


def scenes_of(pr, tid, version):
    """The scenes a draft shows, if they are still there, in the same order and with the same total length."""
    if solo(tid):
        return [solo(tid)] if any(s["id"] == solo(tid) for s in pr["project"]["scenes"]) else []
    ids = [s["id"] for s in filming(pr)]
    seconds = [s["seconds"] for s in filming(pr)]
    if tid not in ids:
        return []
    first, last, total = ids.index(tid), ids.index(tid), 0
    while last < len(ids) and total < version.get("seconds", 0):
        total += seconds[last]
        last += 1
    found = ids[first:last]
    return found if total == version.get("seconds") and version.get("scenes") in (None, found) else []


def choose(pr, key, name):
    """Makes an earlier version the current one. It counts as up to date until the script changes again."""
    kind, _, tid = key.partition(":")
    a = pr["assets"].get(key) or {}
    if name and name == a.get("file") and kind == "draft" and a.get("status") != "working":  # in all of its scenes again
        follow_draft(pr, tid, name)
        return join_again(pr)
    version = next((v for v in a.get("versions", []) if v["file"] == name and v.get("mode") == mode()), None)
    final = pr["assets"].get("final:" + tid, {})
    if kind not in ("draft", "film") or not version:
        raise Problem("That version is gone. Reload the page.")
    if "working" in (a.get("status"), final.get("status")):
        raise Problem("Wait until this part is finished, then choose.")
    shown = scenes_of(pr, tid, version) if kind == "draft" else []
    if shown and [s["id"] for s in take_by_id(pr, tid)["scenes"]] != shown:
        # It was filmed when the parts were divided in another way, so divide them that way again.
        scenes = filming(pr)
        ids = [s["id"] for s in scenes]
        after = scenes[ids.index(shown[-1]) + 1:]
        starts = [x for x in pr["starts"] if ids.index(x) < ids.index(tid)] + [tid]
        if after:
            starts += [after[0]["id"]] + [after[c]["id"] for c in best_split(after, longest(pr))]
        pr["starts"] = starts
        settle(pr)
        if pr["starts"] != starts:
            pr["project"]["split"] = "manual"
            for s in scenes[1:]:
                s["cut"] = s["id"] in starts
            settle(pr)
        pr["rev"] += 1
    old = a.get("file")
    bring_back(a, version)
    a["accepted"] = signature(pr, key)
    if final:
        final["error"] = None  # it was about the other version
    if kind == "draft":
        bring_final(pr, tid)
        follow_draft(pr, tid, old)
        join_again(pr)


def bring_final(pr, tid):
    """The 1080p version that was made from the current draft, if there is one."""
    final, wanted = pr["assets"].get("final:" + tid, {}), signature(pr, "final:" + tid)
    match = next((v for v in final.get("versions", []) if v.get("made_from") == wanted), None)
    if final.get("made_from") != wanted and match and final.get("status") != "working":
        bring_back(final, match)


def recall(pr):
    """After a change of the model: shows what this model has filmed of the present parts, and the film that was joined from that."""
    for t in takes(pr):
        key = "draft:" + t["id"]
        a = pr["assets"].get(key)
        if not a or a.get("status") == "working":
            continue
        now, ids = signature(pr, key), [s["id"] for s in t["scenes"]]

        def value(v):
            """2 = filmed by this model from the present text, 1 = only by this model, 0 = neither."""
            if v.get("mode") != mode() or v.get("model", "kling") != take_model(pr, t) or scenes_of(pr, t["id"], v) != ids:
                return 0
            return 2 if now in (v.get("made_from"), v.get("accepted")) else 1
        best = max(a.get("versions", []), key=lambda v: (value(v), made_at(v["file"])), default=None)
        if best and value(best) > value(a):
            bring_back(a, best)
            bring_final(pr, t["id"])
    film = pr["assets"].get("film", {})
    if film.get("status") != "working" and film.get("made_from") != signature(pr, "film"):
        match = next((v for v in film.get("versions", []) if v.get("made_from") == signature(pr, "film")), None)
        if match:
            bring_back(film, match)


def versions(pr, key):
    """All versions of a draft or a film, oldest first, for the page."""
    a = pr["assets"][key]
    kind, _, tid = key.partition(":")
    if kind not in ("draft", "film"):
        return []
    final = pr["assets"].get("final:" + tid, {})
    sharp = {f.get("made_from") for f in [final] + final.get("versions", []) if f.get("file")}
    numbers = {s["id"]: n for n, s in enumerate(pr["project"]["scenes"], 1)}
    out = []
    for v in ([a] if a.get("file") else []) + a.get("versions", []):
        if v.get("mode") != mode() or v.get("model") == "clip":
            continue
        shown = [numbers[x] for x in scenes_of(pr, tid, v)] if kind == "draft" else []
        made = hashlib.sha256(json.dumps([mode(), v["file"]]).encode()).hexdigest()[:16]  # as in signature() for "final"
        out.append({"file": v["file"], "at": made_at(v["file"]), "seconds": v.get("seconds") or seconds_of(v["file"]),
                    "scenes": shown, "expires": v.get("expires"), "sharp": made in sharp,
                    "quality": v.get("quality"), "again": bool(v.get("draft_id")), "current": v is a,
                    "halves": [sid for sid, (p, q) in scene_times(pr, tid, v["file"]).items() if in_halves(v["file"], p, q)] if kind == "draft" else [],
                    "where": {sid: [round(max(0, p - cut_of(pr, v["file"])["sound"]), 2), round(q - cut_of(pr, v["file"])["sound"], 2)]
                              for sid, (p, q) in scene_times(pr, tid, v["file"]).items()} if kind == "draft" else {},
                    "shown": cut_of(pr, v["file"])["file"] or v["file"], "model": v.get("model", "kling") if kind == "draft" else None})
    return sorted(out, key=lambda v: v["at"])


def find_old_drafts():
    """Drafts and films made before the app kept versions are still in the media folder. List them again.
    They can be watched and joined, but their number at the video service is lost, so not remade in 1080p."""
    known = {v.get("file") for pr in state["projects"] for a in pr["assets"].values() for v in [a] + a.get("versions", [])}
    projects = {pr["id"]: pr for pr in state["projects"]}
    for f in sorted(MEDIA.glob("*.mp4")):
        m = re.fullmatch(r"(draft-[a-z0-9]+|film)(?:-([a-z0-9]+))?-\d{13}\.mp4", f.name)
        pr = m and projects.get(m.group(2) or "first")
        if not pr or f.name in known or not seconds_of(f.name):
            continue
        a = pr["assets"].get(m.group(1).replace("-", ":"))
        # A film that was joined twice from the same parts is the same file twice.
        same = [v for v in [a] + a.get("versions", []) if v.get("file") and (MEDIA / v["file"]).is_file()
                and (MEDIA / v["file"]).stat().st_size == f.stat().st_size] if a else []
        if a and not same:
            a.setdefault("versions", []).append({"file": f.name, "seconds": round(seconds_of(f.name)), "mode": a.get("mode") or "real"})


MAKERS = {"character": (make_character, "jpg"), "person": (make_person, "jpg"), "outfit": (make_outfit, "jpg"), "draft": (make_draft, "mp4"),
          "final": (make_final, "mp4"), "film": (make_film, "mp4"),
          "subtitles": (make_subtitles, "mp4"), "ending": (make_ending, "mp4"), "ideas": (make_ideas, None), "post": (make_post, None), "acting": (make_acting, None)}
WHOLE = ("character", "film", "subtitles", "ending", "ideas", "post", "acting")  # made once for a video, not once for each part


def work(pr, key):
    kind = key.partition(":")[0]
    maker, ext = MAKERS[kind]
    try:
        with lock:
            a = pr["assets"][key]
            made_from = a.setdefault("next_made_from", signature(pr, key))
            made_mode = mode()
        name = "%s-%s-%d.%s" % (key.replace(":", "-"), pr["id"], time.time() * 1000, ext) if ext else ""
        extra = maker(pr, key, MEDIA / name) or {}
        with lock:
            before, old_file = finished(pr) if kind == "film" else None, a.get("file")
            if kind in ("draft", "final", "film"):
                put_aside(a)
            for old in ("pending", "next_made_from", "next_seconds", "next_model", "own", "draft_id", "expires", "service"):
                a.pop(old, None)
            a.update(dict({"made_from": made_from}, **extra), status="ready", file=name, mode=made_mode, error=None)
            if kind == "film":
                follow(pr, before, finished(pr))
            if kind == "draft":
                follow_draft(pr, key.partition(":")[2], old_file)
                for k, x in list(pr["assets"].items()):
                    if x.get("waits") and solo(k[6:]) in (a.get("scenes") or []) and x.get("file"):
                        place_solo(pr, k[6:])
            if kind in ("draft", "final", "film"):  # the pieces may have been changed while the film was joined
                join_again(pr)
    except Exception as e:  # shown next to the take; one failing must not stop the others
        with lock:
            a = pr["assets"][key]
            a.update(status="failed", error=str(e) or type(e).__name__)
            if "pending" not in a:
                a.pop("next_made_from", None)
                a.pop("next_seconds", None)
                a.pop("next_model", None)
    finally:
        with lock:
            save_state()


def save_picture(raw, name):
    """Keeps an uploaded picture as a plain JPG."""
    source = MEDIA / (name + ".upload")
    source.write_bytes(raw)
    try:
        if raw[4:12] in (b"ftypheic", b"ftypheix", b"ftypmif1") and shutil.which("sips"):  # iPhone photos; sips is part of macOS
            subprocess.run(["sips", "-s", "format", "jpeg", str(source), "--out", str(source)],
                           stdin=subprocess.DEVNULL, capture_output=True)
        ffmpeg("-i", source, "-frames:v", 1, "-vf", "scale='min(1536,iw)':-2", "-q:v", 2, MEDIA / name)
    except Problem:
        raise Problem("I could not read that picture. Try a JPG or PNG.")
    finally:
        source.unlink()
    w, h = picture_size(MEDIA / name)
    if min(w, h) < 300 or not 0.4 <= w / h <= 2.5:
        (MEDIA / name).unlink()
        raise Problem("The model needs a picture of at least 300 pixels on each side, and not longer than two and a half "
                      "times its width. This one is %d x %d." % (w, h))


def picture_size(path):
    r = subprocess.run([ffmpeg_path(), "-hide_banner", "-i", str(path)],
                       stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace")
    m = re.search(r"Video:.*?\b(\d{2,5})x(\d{2,5})\b", r.stderr)
    return (int(m.group(1)), int(m.group(2))) if m else (0, 0)


def use_own_picture(pr, raw):
    name = "character-%s-%d.jpg" % (pr["id"], time.time() * 1000)
    save_picture(raw, name)
    with lock:
        if pr["assets"].get("character", {}).get("status") == "working":
            raise Problem("The character is still being made. Wait for it, then add your picture.")
        pr["assets"]["character"] = {"status": "ready", "file": name, "own": True, "mode": mode()}
        forget_lead(pr)
        save_state()


def use_library_picture(pr, key, title, raw, angle):
    """key = an item of the library, or "place", "thing" or "person" for a new one called title.
    angle = one more picture of it, instead of a new first one. A person can have more only next to the user's own photo."""
    name = "%s-%s-%d.jpg" % (key.replace(":", "-"), os.urandom(2).hex(), time.time() * 1000)
    if not re.fullmatch(r"(person|place|thing)(:[a-z0-9]+)?", key):
        raise Problem("Unknown item.")
    save_picture(raw, name)
    with lock:
        if ":" not in key:
            key = add_to_library(pr, key, title)
        item = shelf(pr).get(key)
        if not item or item["status"] == "working":
            raise Problem("Its picture is being made right now, or it was removed. Reload the page.")
        if angle and item.get("file") and (item.get("own") or not key.startswith("person:")):
            if len(item.get("more", [])) >= MOST_ANGLES - 1:
                raise Problem("This can have %d pictures." % MOST_ANGLES)
            if any((MEDIA / f).is_file() and (MEDIA / f).read_bytes() == (MEDIA / name).read_bytes() for f in [item["file"]] + item.get("more", [])):
                (MEDIA / name).unlink()
                raise Problem("This picture is here already.")
            if key.startswith("person:"):
                keep_filmed(lambda: item.setdefault("more", []).append(name), key)
            else:
                item.setdefault("more", []).append(name)
        else:
            item.update(status="ready", file=name, own=True, mode=mode(), error=None)
        save_state()


def make_avatar(pr, key):
    item = library()["assets"][key]
    if not item["about"].strip():
        raise Problem("Describe %s first." % (item["name"] or "this person"))
    item.update(status="working", error=None, look=pr["project"]["look"])
    pool.submit(work, library(), key)


def change_library(pr, body):
    action, key = body.get("action"), str(body.get("key"))
    if action == "add" and body.get("kind") in ("person", "place"):
        add_to_library(pr, body["kind"])
        return save_state()
    item = shelf(pr).get(key)
    if not item:
        raise Problem("This was removed. Reload the page.")
    if action == "edit":
        item.update(name=str(body.get("name") or "")[:60], about=str(body.get("about") or "")[:1000])
        if key.startswith("thing:"):
            item["owner"] = body.get("owner") if body.get("owner") in shelf(pr) else None
    elif action == "keep":  # somebody who was only in this video
        item.pop("only", None)
    elif item["status"] == "working":
        raise Problem("Its picture is being made right now. Wait for it.")
    elif action == "remove":  # the picture stays in the media folder
        del library()["assets"][key]
    elif action == "remove-angle":
        files = [item.get("file")] + item.get("more", [])
        if body.get("file") in files and len(files) > 1:
            files.remove(body["file"])
            def without_it():
                old, item["file"], item["more"] = item["file"], files[0], files[1:]
                if key.startswith("person:") and old != files[0]:  # still the same person, so outfits and videos go along
                    for a in library()["assets"].values():
                        if a.get("base") == old:
                            a["base"] = files[0]
                    for x in state["projects"]:
                        hero = x["assets"].get("character", {})
                        if x.get("lead") == key and hero.get("file") == old:
                            hero["file"] = files[0]
            keep_filmed(without_it, key) if key.startswith("person:") else without_it()
    elif action == "make" and key.startswith("person:"):
        make_avatar(pr, key)
    else:
        raise Problem("Unknown step.")
    save_state()


def is_blank(pr):
    """Whether this is a video that nobody has done anything with."""
    return pr["project"]["title"] == "Untitled video" and not any(s["prompt"].strip() for s in pr["project"]["scenes"]) and not any(
        k.startswith("draft:") for k in pr["assets"])


def use_scenario(pr, text, new, series=None):
    """Replaces the scenes of a video, or makes a new video with the same main character. The new one can be for another series, and then
    it goes on from the last video of that one. A blank video is filled before another one is made."""
    numbered = new
    if new and series and series != pr["series"]:
        pr = next((x for x in reversed(in_list()) if x["series"] == series), None)
        if not pr:
            raise Problem("This series is gone. Reload the page.")
    if is_blank(pr):
        new = False
    found, people = scenario.read(text, pr["project"]["length"], read_key("anthropic")), []
    if read_key("anthropic"):
        with lock:
            known = [a["name"] for k, a in shelf(pr).items() if k.startswith("person:") and a["name"] != NAMELESS
                     and not (new and a.get("only"))]
            known += [n for n in lead_names(pr) if n not in known]
        try:
            people = scenario.people_with_claude(read_key("anthropic"), found["scenes"], known, pr["project"]["character"])
        except Problem as e:  # the scenario itself is fine; people with lines are still found by their names
            print("Claude could not look for new people: %s" % e)
    with lock:
        if new:
            empty = not any(s["prompt"].strip() for s in pr["project"]["scenes"])
            pr = new_project(pr)
            pr.pop("cover", None)
            if not empty:  # only a video that was made to go on from another one hands that on
                pr.pop("opening", None)
                pr.pop("recap", None)
        for s in found["scenes"]:
            s["place"] = "auto"
            s.pop("people", None)  # names, as they stand in the text; cast() finds the people
        pr["found"] = people
        if not new:  # the pieces belong to the old script; what was filmed stays in the list
            pr["edit"], pr["with"], pr["apart"] = None, {}, []
            pr.pop("by_hand", None)
            pr.pop("shows", None)
        length = sum(s["seconds"] for s in found["scenes"])
        if found["note"]:
            pr.pop("direct", None)
        set_project(pr, dict(pr["project"], scenes=found["scenes"], length=length, split="auto", aspect=found["aspect"],
                             caption=found["caption"], title=number_title(pr, found["title"] or ("New scenario" if new else pr["project"]["title"]), numbered)))
        if found["note"]:
            direct(pr, {"note": found["note"]})
        save_state()
    return pr


def start(pr, kind, ids):
    if kind not in MAKERS or kind in ("person", "outfit"):  # change_library() and change_outfit() start these
        raise Problem("Unknown step.")
    if kind == "character" and not pr["project"]["character"].strip():
        raise Problem("Describe the main character first, or use your own picture.")
    if kind == "draft":
        filmed = ids
        d = pr.get("direct")
        if d and d.get("for") != d["note"]:
            raise Problem("Claude is still turning your director's note into acting. Try again in a moment." if pr["assets"].get("acting", {}).get("status") == "working"
                          else "Your director's note is not turned into acting yet. Do that under “People and look” first.")
        for s in (s for i in filmed for s in take_by_id(pr, i)["scenes"]):
            if not s["prompt"].strip():
                raise Problem("Write what happens in “%s” first." % s["title"])
        for t in (take_by_id(pr, i) for i in filmed):
            m, long = MODELS[take_model(pr, t)], next((s for s in t["scenes"] if s["seconds"] > MODELS[take_model(pr, t)]["longest"]), None)
            if long:
                raise Problem("“%s” is %d seconds long, and %s films at most %d at once. Make the scene shorter or choose another model."
                              % (long["title"], long["seconds"], m["title"], m["longest"]))
            if mode() == "real" and take_model(pr, t) != "kling" and not read_key("fal"):
                raise Problem("%s needs a key from fal.ai. Add it in “API settings”." % m["title"])
        with lock:
            linked = cast(pr)
            seen = {k for i in filmed for s in take_by_id(pr, i)["scenes"] for k in linked[s["id"]]["present"] if look(pr, k, s) is None}
            if any(undecided(pr, who) for who in seen):
                raise Problem("Look at the new outfit under “People and look” first: use it or remove it.")
    keys = [kind] if kind in WHOLE else [kind + ":" + take_by_id(pr, i)["id"] for i in ids]
    with lock:
        for key in keys:
            a = pr["assets"].setdefault(key, {})
            if a.get("status") == "working":
                continue
            if kind == "draft" and solo(key[6:]) and "pending" not in a:
                a["room"] = room_of(pr, solo(key[6:]))
            a.update(status="working", error=None, progress=None)
            pool.submit(work, pr, key)
        save_state()


def resume():
    with lock:
        for pr, key, a in [(pr, key, a) for pr in state["projects"] + [library()] for key, a in pr["assets"].items()]:
            if a.get("status") == "working":
                if a.get("pending"):
                    pool.submit(work, pr, key)
                else:
                    a.update(status="failed", error="The app was closed while this was being made. Try again.")
        save_state()


# ---------- web server ----------

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def allowed(self):
        """Only this computer's own page may talk to the app."""
        hosts = {"127.0.0.1:%d" % PORT, "localhost:%d" % PORT}
        origin = self.headers.get("Origin")
        return self.headers.get("Host") in hosts and (
            origin is None or origin in {"http://" + h for h in hosts})

    def reply(self, code, body, kind="application/json", extra=()):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        path, _, query = self.path.partition("?")
        if not self.allowed():
            return self.reply(403, {"error": "Not allowed."})
        if path in ("/youtube", "/instagram"):  # the buttons that open the page of Google or Facebook for signing in
            try:
                mine = account(find_project(urllib.parse.parse_qs(query).get("project", [""])[0])["series"], path[1:])
                where = mine.begin("http://127.0.0.1:%d" % PORT if path == "/youtube" else PORT)
            except (Problem, youtube.Refused) as e:
                return self.message(str(e))
            return self.reply(302, b"", "text/plain", [("Location", where)])
        if path == "/" and "state=" in query and ("code=" in query or "error=" in query):  # they send the person back
            answer = {k: v[0] for k, v in urllib.parse.parse_qs(query).items()}
            where = "instagram" if answer.get("state", "").startswith("ig-") else "youtube"
            try:
                series, mine = self.signing_in(where, lambda a: a.waiting, answer.get("state"))
                more = mine.finish(answer) or {}
            except youtube.Refused as e:
                return self.message(str(e))
            lost = "".join(" But Facebook has cut off “%s”, the account of “%s”, because it was not ticked. Connect again and tick both." % (channel, name)
                           for name, channel in more.get("lost", []))
            if more.get("choose"):
                return self.message("Which Instagram account is for “%s”?%s" % (series, lost),
                                    [("/instagram/choose?" + urllib.parse.urlencode({"state": answer["state"], "id": n}), name) for n, name in more["choose"]])
            return self.message("%s is connected: “%s” for “%s”. You can close this tab and go back to One Minute.%s" % (
                PLACE_NAMES[where], mine.shown()["channel"], series, lost))
        if path == "/instagram/choose":
            answer = {k: v[0] for k, v in urllib.parse.parse_qs(query).items()}
            try:
                series, mine = self.signing_in("instagram", lambda a: a.choices, answer.get("state"))
                mine.choose(answer.get("state"), answer.get("id"))
            except youtube.Refused as e:
                return self.message(str(e))
            return self.message("Instagram is connected: “%s” for “%s”. You can close this tab and go back to One Minute." % (mine.shown()["channel"], series))
        if path == "/":
            return self.reply(200, (HERE / "index.html").read_bytes(), "text/html; charset=utf-8")
        if path == "/api/state":
            with lock:
                wanted = urllib.parse.parse_qs(query).get("project", [""])[0]
                pr = next((x for x in in_list() if x["id"] == wanted), in_list()[0])
                return self.reply(200, view(pr))
        m = re.fullmatch(r"/font/([a-z]+)-(large|small)", path)
        if m and m.group(1) in finish.LETTERS:
            return self.reply(200, (HERE / finish.LETTERS[m.group(1)][m.group(2) == "small"][0]).read_bytes(), "font/ttf")
        m = re.fullmatch(r"/media/([a-z0-9-]+\.(jpg|mp4))", path)
        if m and (MEDIA / m.group(1)).is_file():
            return self.send_media(MEDIA / m.group(1), "image/jpeg" if m.group(2) == "jpg" else "video/mp4")
        self.reply(404, {"error": "Not found."})

    do_HEAD = do_GET

    def signing_in(self, where, kept, number):
        """(title of the series, its Account) that waits for this answer."""
        for (place, series), mine in list(accounts.items()):
            if place == where and number in kept(mine):
                return next((x["title"] for x in state["series"] if x["id"] == series), ""), mine
        raise youtube.Refused("This sign-in is too old. Press “Connect %s” again." % PLACE_NAMES[where])

    def message(self, text, links=()):
        self.reply(200, ("<!doctype html><meta charset=utf-8><title>One Minute</title><meta name=viewport content='width=device-width'>"
                         "<style>:root{color-scheme:light dark}body{font:18px/1.5 system-ui;max-width:34em;margin:20vh auto;padding:0 20px}</style>"
                         "<p>%s</p>%s<script>history.replaceState(null,'','/')</script>" % (html.escape(text), "".join(
                             "<p><a href='%s'>%s</a></p>" % (html.escape(a), html.escape(name)) for a, name in links))).encode(), "text/html; charset=utf-8")

    def send_media(self, path, kind):
        size = path.stat().st_size
        first, last, code = 0, size - 1, 200
        m = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range") or "")
        if m and int(m.group(1)) < size:
            first, code = int(m.group(1)), 206
            last = min(int(m.group(2) or last), last)
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(last - first + 1))
        if code == 206:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (first, last, size))
        self.end_headers()
        if self.command == "HEAD":
            return
        with open(path, "rb") as f:
            f.seek(first)
            left = last - first + 1
            try:
                while left > 0:
                    chunk = f.read(min(1 << 18, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > 30_000_000:
            self.close_connection = True
            return self.reply(413, {"error": "That is too long."})
        raw = self.rfile.read(length)
        path, _, query = self.path.partition("?")
        query = urllib.parse.parse_qs(query)
        picture = path in ("/api/upload", "/api/library-picture", "/api/outfit-picture", "/api/read-file")  # these send a file, not JSON
        if not self.allowed() or self.headers.get("Content-Type") != ("application/octet-stream" if picture else "application/json"):
            return self.reply(403, {"error": "Not allowed."})
        try:
            pr = find_project(query.get("project", [""])[0])
            if path == "/api/read-file":
                return self.reply(200, {"text": scenario.from_file(raw)})
            if picture:
                if path == "/api/upload":
                    use_own_picture(pr, raw)
                elif path == "/api/outfit-picture":
                    use_outfit_picture(pr, query.get("who", [""])[0], raw)
                else:
                    use_library_picture(pr, query.get("key", [""])[0], query.get("name", [""])[0], raw, "angle" in query)
                return self.reply(200, view(pr))
            body = json.loads(raw)
            if path == "/api/footage":
                with lock:
                    return self.reply(200, {"footage": footage(pr)})
            if path == "/api/project":
                with lock:
                    if body.get("rev") != pr["rev"]:
                        # Another tab changed this video. Hand back that version instead of undoing it.
                        return self.reply(409, dict(view(pr), error="This video was changed in another tab, "
                                                    "so the page now shows that version."))
                    set_project(pr, body["project"])
                    save_state()
            elif path == "/api/projects":
                with lock:
                    pr = new_project(pr, bool(body.get("copy")))
                    save_state()
            elif path == "/api/remove":  # {"video": id, "away": True or False}; the project of the request is the one that is open
                with lock:
                    video = find_project(body.get("video"))
                    after = remove_project(video, bool(body.get("away")))
                    pr = after if pr is video or pr.get("removed") else pr
                    save_state()
            elif path == "/api/published":  # a mark that the person sets by hand; posting from the app sets it too
                if body.get("where") not in PLACES_TO_PUBLISH:
                    raise Problem("Choose Instagram or YouTube.")
                with lock:
                    marks = set(pr.get("published", [])) - {body["where"]} | ({body["where"]} if body.get("on") else set())
                    pr["published"] = sorted(marks)
                    save_state()
            elif path == "/api/series":
                title = str(body.get("title") or "").strip()[:80]
                with lock:
                    if body.get("letters") in finish.LETTERS:
                        series_of(pr)["letters"] = body["letters"]
                    elif body.get("new"):
                        pr = new_project(series=add_series(title or "New series"))
                    elif title:
                        series_of(pr)["title"] = title
                    save_state()
            elif path == "/api/direct":
                with lock:
                    direct(pr, body)
                    save_state()
            elif path == "/api/ending":
                text = str(body.get("text") or "")[:160]
                with lock:
                    if body.get("use") == "whole series":
                        series_of(pr)["ending"] = text
                    elif body.get("use") in ("series", "own", "none"):
                        pr["ending"] = {"use": body["use"], "text": text}
                    save_state()
            elif path == "/api/answer":
                with lock:
                    answer(pr, body)
                    save_state()
            elif path == "/api/lead":
                with lock:
                    use_lead(pr, str(body.get("key")))
                    save_state()
            elif path == "/api/script":
                pr = use_scenario(pr, str(body.get("text", "")), bool(body.get("new")), body.get("series"))
            elif path == "/api/library":
                with lock:
                    change_library(pr, body)
            elif path == "/api/opening":  # {"from": video, "back": seconds}, {"from": None}, {"recap": seconds}, or {"next": True} for a new video after this one
                source = pr if body.get("next") else find_project(body["from"]) if body.get("from") else None
                if source:
                    with lock:
                        if not finished(source):
                            raise Problem("Film this video first.")
                        if body.get("next"):
                            pr = new_project(source, copy=False)
                            save_state()
                    set_opening(pr, source, body.get("back", 0))
                elif "recap" in body:
                    set_recap(pr, body["recap"])
                else:
                    with lock:
                        pr.pop("opening", None)
                        pr.pop("recap", None)
                        save_state()
                        join_again(pr)
            elif path == "/api/edit":  # {"edit": pieces}, or {"edit": None} for the parts in the order of the story
                with lock:
                    change_edit(pr, body["edit"])
                    save_state()
                    join_again(pr)
            elif path == "/api/together":  # {"scene", "take"}: a scene is filmed in this take, or on its own ("")
                with lock:
                    film_together(pr, str(body.get("scene")), str(body.get("take") or ""))
                    pr["rev"] += 1
                    save_state()
            elif path == "/api/outfit":
                with lock:
                    change_outfit(pr, body)
                    save_state()
            elif path == "/api/choose":
                with lock:
                    if body.get("scene"):
                        choose_for_scene(pr, str(body.get("key")), str(body.get("file")), str(body["scene"]))
                    else:
                        choose(pr, str(body.get("key")), str(body.get("file")))
                    save_state()
            elif path == "/api/lines":
                with lock:
                    pr["lines"] = clean_lines(body["lines"])
                    save_state()
            elif path == "/api/post":
                with lock:
                    if body.get("back"):
                        pr["post"], pr["old_post"] = pr.get("old_post", {}), pr.get("post", {})
                        number_post(pr, again=True)
                    else:
                        pr["post"] = clean_post(body)
                    save_state()
            elif path == "/api/cut":
                with cutting:
                    cut_opening(pr, str(body.get("id")), body.get("at"))
            elif path == "/api/cover":
                draw_cover(pr, body)
            elif path == "/api/key":
                note = change_key(str(body.get("service")), str(body.get("key") or "").strip(), bool(body.get("remove")))
                return self.reply(200, dict(view(pr), note=note))
            elif path in ("/api/youtube", "/api/instagram"):
                where, what = path[5:], body.get("do")
                mine = account(pr["series"], where)
                if what == "client":
                    mine.save_client(str(body.get("client") or "").strip(), str(body.get("secret") or "").strip())
                elif what == "token" and where == "instagram":
                    mine.use_token("".join(str(body.get("token") or "").split()))
                elif what == "disconnect":
                    mine.disconnect()
                elif what == "forget":
                    mine.forget()
                elif what == "post":
                    start_post(pr, where, body)
                elif what == "look" and where == "youtube":
                    pool.submit(look_at_youtube, pr)
                else:
                    raise Problem("Unknown step.")
            elif path == "/api/film-with":
                if body.get("service") not in SERVICES:
                    raise Problem("Choose a video service.")
                with lock:
                    state["service"] = body["service"]
                    save_state()
            elif path == "/api/make":
                start(pr, str(body.get("kind")), list(body.get("ids") or []))
            else:
                return self.reply(404, {"error": "Not found."})
            self.reply(200, view(pr))
        except (Problem, youtube.Refused) as e:
            self.reply(400, {"error": str(e)})
        except (ValueError, AttributeError, TypeError, KeyError):
            traceback.print_exc()  # for the Terminal window; the page can't say more
            self.reply(400, {"error": "The app could not read that."})


MEDIA.mkdir(parents=True, exist_ok=True)
state = load_state()
# The series whose accounts were connected when the app had only one of each: the one that was posted there, or else the first.
state.setdefault("home", next((x["series"] for x in state["projects"] if any(x.get(w, {}).get("posts") for w in PLACE_NAMES)), state["series"][0]["id"]))

if __name__ == "__main__":
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)  # fails here if the app already runs
    for item in state["projects"]:
        if any(s.get("clip") or s.get("over") or s.get("with") for s in item["project"]["scenes"]):
            continue  # cuts_from_scenes() does the same for these
        item["project"] = clean_project(item["project"])
        if "starts" not in item:  # from an older version, which filled each take up to 45 seconds
            item["starts"], used = [], LONGEST_TAKE
            for s in item["project"]["scenes"]:
                if s["cut"] or used + s["seconds"] > LONGEST_TAKE:
                    item["starts"].append(s["id"])
                    used = 0
                used += s["seconds"]
        settle(item)
    for item in state["projects"]:
        cuts_from_scenes(item)
        after_restart(item)
    save_state()
    start_first_series()
    remember_lead_texts()
    if not state.get("photos_first"):
        keep_filmed(lambda: state.update(photos_first=True))
        save_state()
    if not state.get("places_told"):  # until then, every scene of a group was called the same room, also a park
        keep_filmed(lambda: state.update(places_told=True))
        save_state()
    if not state.get("animals_told"):  # until then, an animal was described like a person
        keep_filmed(lambda: state.update(animals_told=True))
        save_state()
    with lock:  # in earlier versions, scenes that were not filmed yet stayed in the timeline as they were first put together
        for item in state["projects"]:
            replan(item)
            if not item.get("published"):
                number_post(item)
        save_state()
    add_waiting_videos()
    try:
        find_old_drafts()
    except Problem as e:  # without ffmpeg; the app itself still works
        print(e)
    resume()
    threading.Thread(target=look_at_old_drafts, daemon=True).start()
    for item in state["projects"]:  # a film that was put together before it was ever joined
        if item.get("edit") is not None and not item["assets"].get("film"):
            join_again(item)
    print("One Minute is running at http://127.0.0.1:%d  (press Ctrl+C to stop)" % PORT)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        os._exit(0)
