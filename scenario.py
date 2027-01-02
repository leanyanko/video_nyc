"""Reads a pasted or uploaded scenario and turns it into scenes. server.py uses this."""
import io
import re
import zipfile

from finish import Problem, ask_json

LONGEST, SHORTEST = 45, 3  # seconds one scene can have
CLOCK = r"\d+(?::\d\d)?"
SCENE = re.compile(r"^\W*scene\s+(\d+)\s*(?:[—–:.\-]+\s*(.*))?$", re.I)
TIMES = re.compile(r"^\W*(%s)\s*[–—-]\s*(%s)\s*(seconds|secs?|s)?\b\W*(.*)$" % (CLOCK, CLOCK), re.I)
CAPTION = re.compile(r"^\W*(?:end|final|closing)\s+(?:caption|title|card|text)\s*:\s*(.+)$", re.I)
SPEAKER = re.compile(r"^\W*([^\W\d_][\w'’.-]*(?: [^\W\d_][\w'’.-]*)?)\s*(?:\([^)]*\))?\s*:\s*[\"“«]", re.M)
NOT_A_NAME = {"voiceover", "voice over", "vo", "v.o.", "narrator", "her", "him", "she", "he", "me", "i", "them", "they",
              "caption", "text", "title", "on screen", "end caption", "says"}
NOT_NAMES = re.compile(r"(?:she|he|her|him|they|i|it|we|you|then|and)\b|.*\b(?:says|said|asks|adds|whispers|shouts|sighs|reads|voiceover)$", re.I)
SAME_PLACE = re.compile(r"close.?up|montage|insert|same|later|continu", re.I)


def from_file(raw):
    """Text of an uploaded file: plain text, Markdown or Word."""
    if raw[:4] == b"PK\x03\x04":
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as z:
                if z.getinfo("word/document.xml").file_size > 20_000_000:
                    raise Problem("That file is too long.")
                xml = z.read("word/document.xml").decode("utf-8")
        except (KeyError, zipfile.BadZipFile, UnicodeDecodeError):
            raise Problem("I could not read that file. Use a Word (.docx) or text file, or paste the text.")
        import html
        xml = re.sub(r"<w:(?:br|cr)\b[^>]*/>|</w:p>", "\n", re.sub(r"<w:tab\b[^>]*/>", " ", xml))
        return html.unescape(re.sub(r"<[^>]+>", "", xml))
    for code in ("utf-8-sig", "utf-16" if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else "cp1252"):
        try:
            text = raw.decode(code)
        except UnicodeDecodeError:
            continue
        if text.startswith("{\\rtf") or text.startswith("%PDF") or "\0" in text:
            break
        return text
    raise Problem("I could not read that file. Use a Word (.docx) or text file, or paste the text.")


def to_seconds(t):
    m, _, s = t.rpartition(":")
    return int(m or 0) * 60 + int(s)


def headings(lines):
    """Scenes that the text marks itself: 'Scene 1 — Title' with '0–8 seconds' below
    it, or '00–06 sec — Title'. Also returns the lines before the first one."""
    numbered = any(SCENE.match(x) for x in lines)
    scenes, head = [], []
    for line in lines:
        m, t = SCENE.match(line), TIMES.match(line)
        if t:
            start, end = to_seconds(t.group(1)), to_seconds(t.group(2))
            follows = start == (scenes[-1]["until"] if scenes else 0)
            if end <= start or not (t.group(3) or ":" in t.group(1) or follows):
                t = None
        if m:
            title = re.sub(r"\W*%s\s*[–—-]\s*%s\s*(?:seconds|secs?|s)?\W*$" % (CLOCK, CLOCK), "", m.group(2) or "")
            inside = TIMES.match((m.group(2) or "")[len(title):])
            length = to_seconds(inside.group(2)) - to_seconds(inside.group(1)) if inside else None
            scenes.append({"title": title.strip(" *") or "Scene " + m.group(1), "seconds": length, "until": None, "lines": []})
        elif t and numbered and scenes and not scenes[-1]["lines"] and not t.group(4).strip(" *"):
            scenes[-1].update(seconds=end - start, until=end)
        elif t and not numbered:
            scenes.append({"title": t.group(4).strip(" *") or "Scene %d" % (len(scenes) + 1),
                           "seconds": end - start, "until": end, "lines": []})
        else:
            (scenes[-1]["lines"] if scenes else head).append(line)
    return scenes, head


def paragraphs(lines, length):
    """No headings and no Claude: one scene for each paragraph, with time by its number of words."""
    parts = [p.strip() for p in re.split(r"\n\s*\n", "\n".join(lines)) if p.strip()]
    most = max(1, min(8, length // 5))
    while len(parts) > most:  # join the two shortest neighbours
        i = min(range(len(parts) - 1), key=lambda k: len(parts[k]) + len(parts[k + 1]))
        parts[i:i + 2] = [parts[i] + "\n" + parts[i + 1]]
    words = [len(p.split()) + 5 for p in parts]
    scenes = [{"title": " ".join(p.split()[:6]).strip(" .,:;"), "lines": p.split("\n"),
               "seconds": max(SHORTEST, min(LONGEST, round(length * w / sum(words))))} for p, w in zip(parts, words)]
    if scenes:  # rounding can leave a second or two over
        longest = max(scenes, key=lambda s: s["seconds"])
        longest["seconds"] = max(SHORTEST, min(LONGEST, longest["seconds"] + length - sum(s["seconds"] for s in scenes)))
    return scenes


SPLIT = {
    "type": "object", "additionalProperties": False, "required": ["title", "scenes"],
    "properties": {
        "title": {"type": "string"},
        "scenes": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["title", "seconds", "text"],
            "properties": {
                "title": {"type": "string", "description": "Where it happens and when, such as: Kitchen, morning"},
                "seconds": {"type": "integer"},
                "text": {"type": "string"}}}}},
}


def split_with_claude(key, text, length):
    ask = ("Split this scenario for a short video into scenes for filming.\n\n<scenario>\n%s\n</scenario>\n\n"
           "The scenes add up to %d seconds, each one 3 to 45. Start a new scene where the place or the time changes, or "
           "where the action clearly turns. Give each the time its action and its spoken lines need: about 2.5 spoken "
           "words per second. Keep the author's own words, in the author's language, and every spoken line "
           "exactly as written. Put each spoken line on a line of its own, as Name: \"words\", with Voiceover as the "
           "name if it is heard but not said on screen, and Her or Him for the unnamed main character. If there is text to show at the end, "
           "keep it in the last scene as End caption: words. Add nothing that is not in the scenario." % (text, length))
    got = ask_json(key, ask, SPLIT)
    return got["title"], [{"title": s["title"], "seconds": max(SHORTEST, min(LONGEST, s["seconds"])),
                           "lines": s["text"].split("\n")} for s in got["scenes"]]


def speakers(text):
    """Names of the people who have lines, as in Dana: "Hi"."""
    names = [n.title() for n in SPEAKER.findall(text) if n.lower() not in NOT_A_NAME and not NOT_NAMES.match(n)]
    return list(dict.fromkeys(names))


def mentions(name, text):
    return bool(name.strip()) and bool(re.search(r"(?<!\w)%s(?!\w)" % re.escape(name.strip()), text, re.I))


ANIMAL = re.compile(r"\b(dog|puppy|cat|kitten|retriever|labrador|terrier|shepherd|bulldog|poodle|spaniel|corgi|husky|dachshund|beagle|collie|hound|greyhound|"
                    r"pug|chihuahua|mutt|doodle|goldendoodle|labradoodle|schnauzer|rottweiler|dalmatian|tabby|shorthair|rabbit|bunny|parrot|parakeet|bird|horse|pony|hamster|"
                    r"guinea pig|ferret|turtle|pig|goat|duck|chicken)\b", re.I)


# Creatures of fantasy stories. Words such as "dragon" stand in descriptions of people too: a dragon rider, a cloak of dragon scales.
CREATURE = re.compile(r"\b(dragon|dragoness|dragonling|hatchling|wyvern|wyrm|drake|griffin|gryphon|unicorn|pegasus|phoenix|hydra|basilisk|chimera|hippogriff|kraken|"
                      r"sea serpent|direwolf|wolf)\b", re.I)
HUMAN = re.compile(r"\b(woman|man|girl|boy|person|child|toddler|lady|guy)\b", re.I)
ROLE = re.compile(r"\b(women|men|human|(dragon[ -]?)?(rider|slayer|hunter|tamer|keeper|trainer|master|lord|priest|priestess)|knight|king|queen|prince|princess|warrior|soldier|wizard|witch|mage|"
                  r"sorcerer|sorceress|elf|dwarf|villager|blacksmith|bard|boots|cloak|robe|robes|beard|tunic|years old|early (teens|twenties|thirties|forties|fifties|sixties))\b", re.I)


def is_creature(text):
    return bool(CREATURE.search(text)) and not HUMAN.search(text) and not ROLE.search(text)


def animals(text):
    """[(name, look)] of animals that the text introduces, as in: Rex, a grey terrier with a blue collar."""
    told = re.sub(r'["“][^"”\n]*["”]', "", text)
    found = {n: look for n, look in re.findall(r"\b([A-Z][\w'’]+), (an? [^.,;:!?\n]{3,120})", told) if ANIMAL.search(look) or is_creature(look)}
    return [(n, look[0].upper() + look[1:] + ".") for n, look in found.items()]


PEOPLE = {
    "type": "object", "additionalProperties": False, "required": ["people"],
    "properties": {"people": {"type": "array", "items": {
        "type": "object", "additionalProperties": False, "required": ["name", "look"],
        "properties": {"name": {"type": "string", "description": "Exactly as the scenario calls them"},
                       "look": {"type": "string", "description": "One or two sentences"}}}}},
}


def people_with_claude(key, scenes, known, lead):
    """[{"name", "about"}] of the people in these scenes who are not known yet, also those who say nothing."""
    text = "\n\n".join(s["title"] + "\n" + s["prompt"] for s in scenes)
    got = ask_json(key, (
        "Below are the scenes of a short video, a description of its main character, and the people who are already known.\n\n"
        "<scenes>\n%s\n</scenes>\n\n<main_character>\n%s\n</main_character>\n\n<known>\n%s\n</known>\n\n"
        "List every other person who is seen on screen and matters to the story, whether or not they speak. Use the name "
        "the scenes use, or the role if there is no name, such as: the landlord. Leave out the main character, also when "
        "the scenes call them she, he, her or him, and leave out known people, passers-by, crowds, and people who are only "
        "talked about or heard on the phone. An animal with a part in the story counts as a person: describe its breed, size, fur, colors, markings and collar. So does a creature such as a dragon: describe its kind, size, head, horns, wings, tail, skin or scales, colors and eyes. For each person, describe how they look for a casting picture: age, hair, build and clothes. Keep "
        "to what the scenes say and choose the rest so that it suits the story. The list may be empty."
        % (text[:30000], lead or "(not described)", ", ".join(known) or "(nobody)")), PEOPLE)
    return [{"name": p["name"].strip()[:60], "about": p["look"].strip()[:1000]} for p in got["people"][:12] if mentions(p["name"], text)]


NOTE = re.compile(r"^\W*(?:director|acting)(?:[’']?s)?[’']?\s+notes?\b[\W_]*(.*)$", re.I)


def take_note(lines):
    """(note, the other lines). A director's note in the text is for the actors and never becomes part of a scene. Before the first
    scene it goes on until that scene, elsewhere until the next empty line."""
    note, rest, inside, started = [], [], "", False
    first = next((i for i, x in enumerate(lines) if SCENE.match(x) or TIMES.match(x)), None)
    for i, line in enumerate(lines):
        m, heading = NOTE.match(line), SCENE.match(line) or TIMES.match(line)
        if m:
            inside, started = "head" if first is not None and i < first else "part", bool(m.group(1).strip())
            note.append(m.group(1).strip(" *_"))
            continue
        if inside and (heading or (inside == "part" and not line and started)):
            inside = ""
        if inside:
            note.append(line)
            started = started or bool(line)
        else:
            rest.append(line)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(note)).strip(), rest


ACTING = {
    "type": "object", "additionalProperties": False, "required": ["people"],
    "properties": {"people": {"type": "array", "items": {
        "type": "object", "additionalProperties": False, "required": ["name", "acting"],
        "properties": {"name": {"type": "string", "description": "Exactly as in the list of names"},
                       "acting": {"type": "string", "description": "One to three short sentences"}}}}},
}


def acting_with_claude(key, note, scenes, names, now=""):
    """Turns what the director knows about the characters into what an actor lets the audience see, one line for each person. The video
    model gets only these lines, because it shows whatever it is told, and a secret in its order could end up in the picture."""
    got = ask_json(key, (
        "You direct the actors of a short video that an AI video model films. Below are the director's private note, the scenes, the names of "
        "the characters, and the directions written so far.\n\n"
        "<note>\n%s\n</note>\n\n<scenes>\n%s\n</scenes>\n\n<names>\n%s\n</names>\n\n<directions_so_far>\n%s\n</directions_so_far>\n\n"
        "For each character the note says something about, write how that person plays these scenes, so that a viewer feels there is more behind "
        "it without learning what. Say what can be seen and heard: eyes, face, breath, hands, pauses, tone of voice, where the person looks, and at "
        "which moment of the scenes. Be specific to this story, restrained and natural, as in a good film. No mysterious smiles for everybody.\n\n"
        "The video model shows whatever its order mentions, and viewers must not learn the secrets yet. So never write down a secret, a hidden "
        "identity, a hidden relation or a hidden motive, not even as a hint, a comparison or a \"not\". Nothing about anybody's body, skin, eye color, clothes "
        "or powers changes. Don't add or change spoken words or actions that alter the story. If the note says that something may be seen openly, it "
        "may be written. Keep what the directions so far say where it still fits the note, because the director may have edited it. Write in English. "
        "If the note says nothing that an actor can play, return an empty list."
        % (note, "\n\n".join(s["title"] + "\n" + s["prompt"] for s in scenes), "\n".join(names) or "(none)", now or "(none)")), ACTING)
    return "\n".join("%s: %s" % (p["name"].strip().replace(":", ""), " ".join(p["acting"].split())) for p in got["people"] if p["name"].strip() and p["acting"].strip())


def read(text, length=LONGEST, claude_key=""):
    """{"title", "scenes": [{"title", "seconds", "prompt", "place", "people"}], "caption", "aspect", "people"}
    Here "place" and "people" are names, as they stand in the text."""
    lines = [x.strip() for x in text.replace("\r", "").split("\n")]
    note, lines = take_note(lines)
    if not any(lines):
        raise Problem("Paste the scenario first.")
    title = ""
    scenes, head = headings(lines)
    if not scenes and claude_key:
        title, scenes = split_with_claude(claude_key, "\n".join(lines).strip()[:30000], length)
        head = []
    elif not scenes:
        scenes, head = paragraphs(lines, length), []
    elif len([x for x in head if x]) and len(head[0]) <= 100:
        title = next(x for x in head if x).strip(" #*\"“”")
    caption, out = "", []
    for s in scenes:
        kept = []
        for line in s["lines"]:
            m = CAPTION.match(line)
            if m:
                caption = m.group(1).strip(" *\"“”")
            elif line:
                kept.append(line)
        seconds = s["seconds"] or 8
        if not SHORTEST <= seconds <= LONGEST:
            raise Problem("Scene “%s” is %d seconds. A scene can be %d to %d seconds."
                          % (s["title"], seconds, SHORTEST, LONGEST))
        out.append({"title": s["title"], "seconds": seconds, "prompt": "\n".join(kept) or s["title"]})
    whole = "\n".join(s["prompt"] for s in out)
    people = speakers(whole)
    place = ""
    for s in out:
        s["people"] = [n for n in people if re.search(r"\b%s\b" % re.escape(n), s["prompt"], re.I)]
        named = re.sub(r"^(?:int|ext)\b[./ ]*", "", re.split(r"[,(–—]| - ", s["title"])[0].strip(), flags=re.I).strip()
        if not SAME_PLACE.search(s["title"]):
            place = named if 0 < len(named.split()) <= 3 else ""
        s["place"] = place
    return {"title": title[:120] or caption[:120], "scenes": out, "caption": caption, "people": people, "note": note[:4000],
            "aspect": "16:9" if re.search(r"16\s*:\s*9", " ".join(head)) else "9:16"}
