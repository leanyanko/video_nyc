"""Subtitles and cover pictures for a finished video. server.py uses these.

The packages from requirements.txt are imported where they are needed, so the
rest of the app works without them.
"""
import base64
import hashlib
import json
import re
import subprocess
import sys
import tarfile
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
# The lettering of a series: {name: [(file, weight or None, size) for large words, the same for subtitles and small lines]}. Letters of old
# scripts are hard to read when they are small and gone after two seconds, so the small ones are plainer.
LETTERS = {"modern": [("Montserrat.ttf", 0, 1), ("Montserrat.ttf", 0, 1)],
           "gothic": [("PirataOne-Regular.ttf", None, 1.12), ("GrenzeGotisch.ttf", 800, 1.16)],
           "manuscript": [("UnifrakturCook-Bold.ttf", None, 1.06), ("Almendra-Bold.ttf", None, 1.1)],
           "heavy": [("NewRocker-Regular.ttf", None, 1), ("GermaniaOne-Regular.ttf", None, 1.06)]}
YELLOW = (255, 200, 20)

# NVIDIA Parakeet TDT 0.6B v2, an open speech model for English (CC-BY-4.0),
# in the form the sherpa-onnx project publishes. It runs on this computer.
SPEECH_MODEL = "sherpa-onnx-nemo-parakeet-tdt-0.6b-v2-int8"
SPEECH_URL = "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/%s.tar.bz2" % SPEECH_MODEL
SPEECH_SHA256 = "32138e576b4f074155bb3c51f3a7c242c741948b5fce2c6e670cfbf43ccd4775"
SPEECH_FILES = ("encoder.int8.onnx", "encoder.int8.weights", "decoder.int8.onnx",
                "joiner.int8.onnx", "tokens.txt", "ort.config")

CLAUDE = "claude-opus-5-6"


class Problem(Exception):
    """An error worth showing to the person as it is."""

    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


def missing(e):
    return Problem("A package is missing (%s). Close the app and start it again with start.command while you are "
                   "online, so that it can install it." % e.name)


# ---------- speech to text ----------

def get_speech_model(folder, tell):
    """Downloads the model the first time. tell(text) reports progress."""
    home = folder / SPEECH_MODEL
    if home.is_dir():
        return home
    folder.mkdir(parents=True, exist_ok=True)
    archive, unpacked = folder / "download.part", folder / "unpacking"
    digest, done, shown = hashlib.sha256(), 0, -1
    try:
        with urllib.request.urlopen(SPEECH_URL, timeout=60) as r, open(archive, "wb") as f:
            total = int(r.headers.get("Content-Length") or 0)
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                f.write(chunk)
                digest.update(chunk)
                done += len(chunk)
                if done // 10_000_000 != shown:
                    shown = done // 10_000_000
                    tell("Downloading the speech model, once only: %d of %d MB" % (done / 1e6, total / 1e6))
        if digest.hexdigest() != SPEECH_SHA256:
            raise Problem("The speech model did not download completely. Try again.")
        tell("Unpacking the speech model…")
        unpacked.mkdir(exist_ok=True)
        with tarfile.open(archive, "r:bz2") as tar:
            for item in tar:
                name = Path(item.name).name
                if item.isfile() and name in SPEECH_FILES:
                    with tar.extractfile(item) as source, open(unpacked / name, "wb") as f:
                        while True:
                            chunk = source.read(1 << 20)
                            if not chunk:
                                break
                            f.write(chunk)
        unpacked.rename(home)
    except OSError as e:
        raise Problem("The speech model could not be downloaded: %s" % e)
    finally:
        archive.unlink(missing_ok=True)
    return home


def listen(wav, model):
    """Runs this file as its own program, so the model's memory is freed afterwards."""
    r = subprocess.run([sys.executable, __file__, str(wav), str(model)], stdin=subprocess.DEVNULL,
                       capture_output=True, text=True, encoding="utf-8")
    if r.returncode:
        if "ModuleNotFoundError" in r.stderr:
            raise missing(ImportError(name="sherpa-onnx"))
        raise Problem("The speech model stopped: " + r.stderr.strip()[-300:])
    return to_lines(json.loads(r.stdout.splitlines()[-1]))


def transcribe(wav, model):
    """[[start, end, word], ...] from a 16 kHz mono file."""
    import wave
    import numpy
    import sherpa_onnx
    with wave.open(wav) as w:
        sound = numpy.frombuffer(w.readframes(w.getnframes()), numpy.int16).astype(numpy.float32) / 32768
    files = {n: "%s/%s.int8.onnx" % (model, n) for n in ("encoder", "decoder", "joiner")}
    reader = sherpa_onnx.OfflineRecognizer.from_transducer(
        tokens=model + "/tokens.txt", num_threads=4, model_type="nemo_transducer", **files)
    stream = reader.create_stream()
    stream.accept_waveform(16000, sound)
    reader.decode_stream(stream)
    words = []
    for token, at in zip(stream.result.tokens, stream.result.timestamps):
        if token.startswith(" ") or not words:
            words.append([at, at + 0.3, token.strip()])
        else:
            words[-1][2] += token
            if re.search(r"\w", token):  # a full stop can be timed long after the word it ends
                words[-1][1] = at + 0.3
    return words


def to_lines(words, longest=36):
    """Groups words into short subtitles: a new one after a sentence or a pause,
    and long sentences cut near the middle, at a comma if there is one."""
    phrases = []
    for w in words:
        if not phrases or w[0] - phrases[-1][-1][1] > 0.7 or phrases[-1][-1][2][-1:] in ".?!":
            phrases.append([])
        phrases[-1].append(w)

    def text(ws):
        return " ".join(w[2] for w in ws)

    def cut(ws):
        if len(text(ws)) <= longest or len(ws) < 2:
            return [ws]
        i = min(range(1, len(ws)), key=lambda k: abs(len(text(ws[:k])) - len(text(ws[k:])))
                - (12 if ws[k - 1][2][-1:] in ",;:" else 0))
        return cut(ws[:i]) + cut(ws[i:])
    for a, b in zip(phrases, phrases[1:]):
        if b[0][0] - a[-1][1] > 2 and a[-1][2][-1:] not in ".?!":  # another scene, so another sentence
            a[-1][2] = a[-1][2].rstrip(",;:") + "."
            b[0][2] = b[0][2][:1].upper() + b[0][2][1:]
    parts = [p for ws in phrases for p in cut(ws)]
    lines = []
    for i, ws in enumerate(parts):
        after = parts[i + 1][0][0] if i + 1 < len(parts) else 1e9
        end = min(max(ws[-1][1] + 0.4, ws[0][0] + 1), after)
        lines.append({"start": round(ws[0][0], 2), "end": round(end, 2), "text": text(ws)})
    return lines


# ---------- the first moment of a take ----------

RATE, WIDTH = 24, 72  # pictures per second and their width, for find_action()


def small_frames(ffmpeg, video, seconds):
    """The start of a video as small grey pictures."""
    import numpy
    r = subprocess.run([ffmpeg, "-v", "error", "-i", str(video), "-t", str(seconds), "-vf", "fps=%d,scale=%d:-2,format=gray" % (RATE, WIDTH),
                        "-f", "image2pipe", "-c:v", "pgm", "-"], stdin=subprocess.DEVNULL, capture_output=True)
    size = re.match(rb"P5\s(\d+) (\d+)\s255\s", r.stdout)
    if not size:
        return []
    w, h, head = int(size.group(1)), int(size.group(2)), size.end()
    data = numpy.frombuffer(r.stdout, numpy.uint8)
    return data[:len(data) // (head + w * h) * (head + w * h)].reshape(-1, head + w * h)[:, head:].reshape(-1, h, w).astype(float)


def likeness(frame, picture):
    """How well a picture, at its best place in the frame, matches it: 1 is the same. Brightness and contrast don't matter."""
    import numpy
    h, w = picture.shape
    p = picture - picture.mean()
    size = frame.shape
    f = frame - frame.mean()
    match = numpy.fft.irfft2(numpy.fft.rfft2(f) * numpy.conj(numpy.fft.rfft2(p, size)), size)[:size[0] - h + 1, :size[1] - w + 1]

    def sums(x):
        s = numpy.pad(x, ((1, 0), (1, 0))).cumsum(0).cumsum(1)
        return s[h:, w:] - s[:-h, w:] - s[h:, :-w] + s[:-h, :-w]
    spread = sums(f * f) - sums(f) ** 2 / (h * w)
    return float((match / numpy.sqrt(numpy.maximum(spread, h * w * 25) * max((p * p).sum(), 1))).max())


def find_halves(ffmpeg, video):
    """[[from, to]] in seconds: where a video shows two pictures above or beside each other instead of one. Their border is a straight
    line across the whole frame that stays where it is, while the edge of a table moves with the camera or has somebody in front of it."""
    wide, high, out = 96, 640, []
    for turned in ("", "transpose=1,"):
        raw = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-i", str(video), "-an", "-vf", "fps=1,%sscale=%d:%d:flags=area,format=gray" % (turned, wide, high),
                              "-f", "rawvideo", "-"], stdin=subprocess.DEVNULL, capture_output=True).stdout
        if not raw:
            raise Problem("The video cannot be read.")
        size, middle, lines = wide * high, range(high * 3 // 10, high * 7 // 10), []
        for i in range(0, len(raw) - size + 1, size):
            rows = [raw[i + y * wide:i + (y + 1) * wide] for y in range(high)]
            lines.append({y for y in middle if sum(abs(a - b) > 10 for a, b in zip(rows[y], rows[y + 3])) >= 0.85 * wide})
        least = max(3, min(8, round(0.8 * len(lines))))
        for y in middle:
            begin = None
            for n in range(len(lines) + 1):
                there = n < len(lines) and lines[n] & {y - 1, y, y + 1}
                if there and begin is None:
                    begin = n
                if not there and begin is not None:
                    if n - begin >= least:
                        out.append([begin, n])
                    begin = None
    joined = []
    for begin, end in sorted(out):
        if joined and begin <= joined[-1][1]:
            joined[-1][1] = max(end, joined[-1][1])
        else:
            joined.append([begin, end])
    return joined


def find_action(ffmpeg, video, pictures, longest=4):
    """When the reference pictures are gone and the film begins, in seconds. The model films on from one picture that
    holds all reference pictures side by side, so many takes start with it: some leave it with a cut, others move out of it.
    0 = the take starts right away. None = the pictures are still there after the longest time."""
    from PIL import Image
    import numpy
    frames = small_frames(ffmpeg, video, longest + 1)
    if not len(frames):
        return 0
    high, wide = frames[0].shape
    sizes = []
    for p in pictures:
        with Image.open(p) as im:
            im = im.convert("L")
            for w in numpy.unique(numpy.geomspace(wide / 5, wide, 22).astype(int)):
                h = round(im.height * w / im.width)
                if 12 <= h <= high:
                    sizes.append((p, w, numpy.asarray(im.resize((int(w), h), Image.BOX), float)))
    seen = {p for p, _, x in sizes if likeness(frames[0], x) > 0.85}
    if not seen:
        return 0
    sizes = [x for x in sizes if x[0] in seen]
    change = [0.0] + [float(abs(a - b).mean()) for a, b in zip(frames[1:], frames)]
    # A single picture that fills the frame has no edges to leave, so a smaller difference counts there.
    end = next((n for n, f in enumerate(frames) if all(likeness(f, x) < (0.9 if w > 0.9 * wide else 0.8) for _, w, x in sizes)), None)
    if end is None or end > longest * RATE:
        return None
    after = min(end + round(1.5 * RATE), len(change) - 1)
    cut = next((n for n in range(end, min(end + RATE, after)) if change[n] > 30 and change[n] > 4 * max(change[n - 1], change[n + 1])), None)
    if cut is not None:  # what is left of the pictures goes with a cut
        return round(cut / RATE, 3)

    def bars(f):
        """Black beside the pictures, down a good part of the left or right edge."""
        return max((f[:, x] < 18).mean() for x in (0, -1)) > 0.3
    if bars(frames[0]):
        while end < after and bars(frames[end]):
            end += 1
    # The pictures may still be sliding out. That movement ends at once, unlike the movement of a scene.
    for n in range(end, after):
        if change[n] < 6:
            break
        if change[n + 1] < change[n] / 3:
            end = n + 1
            break
    return round(end / RATE, 3)


# ---------- drawing ----------

def fitting(letters, *texts):
    """Modern letters for a text with signs that the others don't have, such as Cyrillic ones."""
    return letters if letters in LETTERS and not re.search(r"[^\s!-~\u00c0-\u00d6\u00d8-\u00f6\u00f8-\u00ff’‘“”…—–]", "".join(texts)) else "modern"


def font(size, weight, letters="modern", small=False):
    try:
        from PIL import ImageFont
    except ImportError as e:
        raise missing(e)
    file, own, scale = LETTERS[letters][small]
    f = ImageFont.truetype(str(HERE / file), round(size * scale))
    if own is not None:
        f.set_variation_by_axes([own or weight])
    return f


def wrap(text, f, width):
    """Lines that fit the width, or None if a single word is too wide."""
    out = []
    for part in text.split("\n"):
        line = ""
        for word in part.split():
            if f.getlength(word) > width:
                return None
            longer = (line + " " + word).strip()
            if f.getlength(longer) > width:
                out.append(line)
                line = word
            else:
                line = longer
        if line:
            out.append(line)
    return out


def picture_size(path):
    font(20, 800)  # reports a missing package before the import below
    from PIL import Image
    with Image.open(path) as picture:
        return picture.size


def balance(words, count, width_of):
    """Splits words into this many lines so that the widest line is as narrow as possible."""
    best = {0: (0, [])}  # words used -> (widest line, lines)
    for _ in range(count):
        step = {}
        for used, (widest, lines) in best.items():
            for end in range(used + 1, len(words) + 1):
                line = " ".join(words[used:end])
                option = (max(widest, width_of(line)), lines + [line])
                if end not in step or option[0] < step[end][0]:
                    step[end] = option
        best = step
    return best[len(words)]


def drawable(text):
    return re.sub("[\u2600-\u27bf\ufe0f\U00010000-\U0010ffff]", "", text).strip()  # the font has no emoji


def subtitle_strip(text, w, h, size, letters="modern"):
    """A see-through picture as wide as the video, with the text in its middle."""
    font(20, 800)  # reports a missing package before the import below
    from PIL import Image, ImageDraw
    lines, letters = None, fitting(letters, drawable(text))
    while not lines and size > 10:
        f = font(size, 800, letters, True)
        lines = wrap(drawable(text), f, w * 0.8)
        if lines and len(lines) > 3:
            lines = None
        size -= 2
        if not drawable(text):
            break
    strip = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    if lines:
        ImageDraw.Draw(strip).multiline_text((w / 2, h / 2), "\n".join(lines), font=f, fill="white", anchor="mm",
                                             align="center", spacing=size * 0.2,
                                             stroke_width=max(2, round(size * 0.13)), stroke_fill=(0, 0, 0, 235))
    return strip


def draw_cover(still, text, place, size, target, letters="modern"):
    """The still, filling the cover, with large text at the top or the bottom."""
    font(20, 900)  # reports a missing package before the import below
    from PIL import Image, ImageDraw, ImageOps
    w, h = size
    # Some films have a thin black edge, so zoom in a little.
    picture = ImageOps.fit(Image.open(still).convert("RGB"), size, Image.Resampling.LANCZOS, bleed=0.02)
    text = drawable(text)
    letters = fitting(letters, text)
    if text:
        # Instagram's profile grid shows only the middle 3:4 of a tall cover. Keep the text inside it.
        edge = (h - w * 4 / 3) / 2 + h * 0.035 if h > w else h * 0.08
        width, tallest = w * 0.86, h * (0.3 if h > w else 0.5)
        points, lines, typed = 0, [], [x.strip() for x in text.split("\n") if x.strip()]
        words = text.split()
        for count in range(1, min(6, len(words) + 1)):
            f = font(100, 900, letters)
            split = (max(map(f.getlength, typed)), typed) if len(typed) > 1 else balance(words, count, f.getlength)
            room = int(min(100 * width / split[0], tallest / len(split[1]) / 1.02, w * 0.17))
            if room > points * 1.1:  # more lines only if the letters become clearly larger
                points, lines = room, split[1]
        f, step = font(points, 900, letters), points * 1.02
        block = step * len(lines)
        top = edge if place == "top" else h - edge - block
        # Darken the picture behind the text, softly, so that the text can be read on anything.
        fade = Image.new("L", (1, h))
        for y in range(h):
            inside = (top + block + h * 0.12 - y) if place == "top" else (y - top + h * 0.12)
            fade.putpixel((0, y), round(190 * max(0, min(1, inside / (h * 0.24)))))
        picture.paste((8, 10, 14), (0, 0, w, h), fade.resize(size))
        draw = ImageDraw.Draw(picture)
        for i, line in enumerate(lines):
            draw.text((w * 0.07, top + step * (i + 0.5)), line, font=f, anchor="lm",
                      fill=YELLOW if i == len(lines) - 1 and len(lines) > 1 else "white")
    picture.save(target, "JPEG", quality=92)


def draw_ending(still, text, target, letters="modern"):
    """The end screen: the last picture of the video, blurred and dark, with text in the middle.
    The first line is large, the lines below it are smaller and yellow."""
    font(20, 900)  # reports a missing package before the import below
    from PIL import Image, ImageDraw, ImageFilter
    picture = Image.open(still).convert("RGB")
    w, h = picture.size
    small = picture.resize((w // 8, h // 8)).filter(ImageFilter.GaussianBlur(w / 160)).resize((w, h), Image.Resampling.BICUBIC)
    picture = Image.blend(small, Image.new("RGB", (w, h), (8, 10, 14)), 0.66)
    parts = [x.strip() for x in drawable(text).split("\n") if x.strip()]
    size, letters = min(w, h) * 0.13, fitting(letters, *parts)
    while parts:
        rows = []  # (text, font, height, color)
        for n, part in enumerate(parts):
            f = font(round(size * (0.55 if n else 1)), 700 if n else 900, letters, n > 0)
            lines = wrap(part, f, w * 0.8)
            rows += [(x, f, f.size * (1.25 if n else 1.1), YELLOW if n else "white") for x in lines or [""]]
            if not lines or len(lines) > 3:
                rows = []
                break
        gap = size * 0.4 if len(parts) > 1 else 0
        if (rows and sum(x[2] for x in rows) + gap < h * 0.6) or size < 14:
            break
        size *= 0.94
    draw, tall = ImageDraw.Draw(picture), sum(x[2] for x in rows) + gap if parts else 0
    y = (h - tall) / 2
    for i, (line, f, height, color) in enumerate(rows if parts else []):
        if i and color != rows[i - 1][3]:
            y += gap
        draw.text((w / 2, y + height / 2), line, font=f, anchor="mm", fill=color)
        y += height
    picture.save(target)


# ---------- ideas from Claude ----------

IDEAS = {
    "type": "object", "additionalProperties": False, "required": ["ideas"],
    "properties": {"ideas": {"type": "array", "items": {
        "type": "object", "additionalProperties": False, "required": ["text", "picture", "place"],
        "properties": {
            "text": {"type": "string", "description": "The words on the cover, at most 45 characters"},
            "picture": {"type": "integer", "description": "Number of the still to put it on"},
            "place": {"type": "string", "enum": ["top", "bottom"], "description": "Where the text covers no face"},
        }}}},
}


def ask_claude(key, use):
    """Runs use(client) and turns its errors into plain words."""
    try:
        import anthropic
    except ImportError as e:
        raise missing(e)
    try:
        return use(anthropic.Anthropic(api_key=key))
    except anthropic.AuthenticationError:
        raise Problem("Anthropic did not accept the key. Check it and paste it again.", 401)
    except anthropic.PermissionDeniedError as e:
        raise Problem("This Anthropic key is not allowed to do that: %s" % e.message, 403)
    except anthropic.RateLimitError:
        raise Problem("Anthropic is limiting this account right now. Try again in a minute.", 429)
    except anthropic.APIStatusError as e:
        raise Problem("Anthropic answered with error %s: %s" % (e.status_code, e.message), e.status_code)
    except anthropic.APIConnectionError:
        raise Problem("Could not reach Anthropic. Check the internet connection.")


def ask_json(key, content, schema):
    """One question to Claude, answered in the form that schema describes."""
    def use(client):
        # extra_body, because the newest options are not named arguments in the older
        # package that Python 3.9 gets. "fallbacks" lets another Claude model answer
        # if this one's safety check declines.
        return client.beta.messages.create(
            model=CLAUDE, max_tokens=16000, betas=["server-side-fallback-2026-07-01"],
            messages=[{"role": "user", "content": content}],
            extra_body={"fallbacks": "default", "output_config": {
                "effort": "low", "format": {"type": "json_schema", "schema": schema}}})
    answer = ask_claude(key, use)
    if answer.stop_reason != "end_turn":
        raise Problem("Claude did not finish its answer (%s). Try again." % answer.stop_reason)
    try:
        return json.loads(next(b.text for b in reversed(answer.content) if b.type == "text"))
    except (StopIteration, ValueError):
        raise Problem("Claude's answer could not be read. Try again.")


def check_claude_key(key):
    ask_claude(key, lambda client: client.models.list(limit=1))  # free


def suggest(key, script, spoken, stills):
    """Cover ideas. stills = [(second, JPEG bytes), ...]"""
    content = []
    for n, (_, picture) in enumerate(stills, 1):
        content += [{"type": "text", "text": "Still %d" % n},
                    {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                 "data": base64.b64encode(picture).decode()}}]
    content.append({"type": "text", "text": (
        "These are stills from a finished short video, in order. Below are its script and the words spoken in it.\n\n"
        "<script>\n%s\n</script>\n\n<spoken>\n%s\n</spoken>\n\n"
        "Write 4 different texts for its cover picture on Instagram Reels and YouTube Shorts. People decide in a "
        "moment whether to tap, so each text has to say what this story is about and make them curious. Use the "
        "main character's own voice and humor, in English, true to what happens in the video, without giving away "
        "the ending. 2 to 8 words each, no hashtags, no emoji. For each text choose the still that suits it best: "
        "a clear, sharp face or a telling moment, with calm space at the top or bottom for the text."
        % (script, spoken or "(not transcribed)"))})

    ideas = ask_json(key, content, IDEAS)["ideas"]
    return [{"text": i["text"][:120], "place": i["place"],
             "at": stills[max(1, min(len(stills), i["picture"])) - 1][0]} for i in ideas[:6]]


# ---------- texts for the post ----------
# Limits on December 28, 2026. Instagram: 2,200 characters and, since December 2025, 5 hashtags.
# YouTube: title 100, description 5,000, all tags together 500 characters, and no < or >. YouTube shows
# up to three hashtags of the description beside the title, and says that tags play a minimal role.

POST_LIMITS = {"instagram": 2200, "title": 100, "description": 5000, "tags": 500}
INSTAGRAM_HASHTAGS = 5
POST = {
    "type": "object", "additionalProperties": False, "required": ["instagram", "youtube"],
    "properties": {
        "instagram": {
            "type": "object", "additionalProperties": False, "required": ["caption", "hashtags"],
            "properties": {"caption": {"type": "string", "description": "Without hashtags"},
                           "hashtags": {"type": "array", "items": {"type": "string"}, "description": "3 to 5"}}},
        "youtube": {
            "type": "object", "additionalProperties": False, "required": ["title", "description", "hashtags", "tags"],
            "properties": {"title": {"type": "string"},
                           "description": {"type": "string", "description": "Without hashtags"},
                           "hashtags": {"type": "array", "items": {"type": "string"}, "description": "2 or 3"},
                           "tags": {"type": "array", "items": {"type": "string"}, "description": "8 to 12"}}}},
}


def hashtags(words, most):
    clean = [re.sub(r"\W", "", w) for w in words]
    return " ".join(["#" + w for w in dict.fromkeys(clean) if w][:most])


def tags_length(tags):
    """As YouTube counts: a separator between tags, and quotation marks around a tag with spaces."""
    return sum(len(t) + (2 if " " in t else 0) for t in tags) + max(0, len(tags) - 1)


def write_post(key, script, spoken, cover):
    """{"instagram", "title", "description", "tags"}: texts ready to paste."""
    got = ask_json(key, (
        "Below are the script of a finished short vertical video, the words spoken in it, and the text on its cover picture.\n\n"
        "<script>\n%s\n</script>\n\n<spoken>\n%s\n</spoken>\n\n<cover>\n%s\n</cover>\n\n"
        "Write the texts for posting it, in English, once for Instagram Reels and once for YouTube Shorts. They work "
        "differently, so don't reuse sentences.\n\n"
        "Instagram: a caption for people who are scrolling. Only the beginning shows before \"more\", so the first line, under "
        "125 characters, has to make them stop. Then 1 to 3 short lines in the main character's voice, and at the end one "
        "easy question that this story makes people want to answer. Put the words somebody would search for into natural "
        "sentences. 3 to 5 hashtags: specific to the subject, the mood and the people it is for, not generic ones such "
        "as #viral, #fyp or #reels.\n\n"
        "YouTube: for people who search and for the feed. The title is under 60 characters with the most important words "
        "first, true to the video, without capitals for whole words. The description starts with one or two sentences that "
        "say plainly what happens and who it is for, using the one or two main search words that are also in the title, then one or two more "
        "sentences about the story. 2 or 3 hashtags. 8 to 12 tags: phrases people would type, including common other "
        "spellings of the main words.\n\n"
        "Leave out the numbers of the season and the episode, because they are added afterwards. Say only what the script and the spoken words support. Don't give away the ending, invent links, names or later episodes, "
        "or say that the video is a true story. The script may have scenes that turned out differently, so stay with the main events."
        % (script, spoken or "(not transcribed)", cover or "(none)")), POST)
    insta, tube = got["instagram"], got["youtube"]
    tags = []
    for t in tube["tags"]:
        t = re.sub(r"[<>,#\"]", "", t).strip()
        if len(t) > 1 and t not in tags and tags_length(tags + [t]) <= POST_LIMITS["tags"]:
            tags.append(t)

    def join(text, words, limit):
        text = re.sub(r"[<>]", "", re.sub(r"(?<!\w)#\w+", "", text)).strip()
        return text[:limit - len(words) - 2].rstrip() + ("\n\n" + words if words else "")
    return {"instagram": join(insta["caption"], hashtags(insta["hashtags"], INSTAGRAM_HASHTAGS), POST_LIMITS["instagram"]),
            "title": re.sub(r"[<>]", "", tube["title"]).strip()[:POST_LIMITS["title"]],
            "description": join(tube["description"], hashtags(tube["hashtags"], 3), POST_LIMITS["description"]),
            "tags": ", ".join(tags)}


if __name__ == "__main__":
    print(json.dumps(transcribe(sys.argv[1], sys.argv[2])))
