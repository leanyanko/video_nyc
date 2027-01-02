"""Everything that talks to Google: signing in to YouTube, and uploading a video with its texts and cover.

The person makes their own Google "OAuth client" and signs in on Google's page, so the app never sees a password.
Google sends the browser back to this app on this computer. What Google hands out is kept in one file next to the
other keys (data/key-youtube), readable by this user only. It is never shown on the page or put in a message.
"""

import base64
import hashlib
import http.client
import json
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

STAND_IN = os.environ.get("TEST_GOOGLE")  # a local copy of Google's answers, for tests
SIGN_IN = STAND_IN + "/auth" if STAND_IN else "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN = (STAND_IN or "https://oauth2.googleapis.com") + "/token"
REVOKE = (STAND_IN or "https://oauth2.googleapis.com") + "/revoke"
API = (STAND_IN or "https://www.googleapis.com") + "/youtube/v3/"
UPLOAD = (STAND_IN or "https://www.googleapis.com") + "/upload/youtube/v3/"
# "upload" adds videos and covers. "readonly" tells which channel this is, and whether a video is ready and public.
SCOPES = ("https://www.googleapis.com/auth/youtube.upload", "https://www.googleapis.com/auth/youtube.readonly")
PRIVACY = ("private", "unlisted", "public")
CATEGORY = "22"  # People & Blogs


class Refused(Exception):
    """Something went wrong; the message is meant for the person. gone = the saved sign-in no longer works,
    lost = the connection broke, so nobody knows how much arrived, blocked = the platform lets this app do nothing for now,
    unprocessed = everything arrived, but the platform gave up on it."""
    def __init__(self, text, code=0, gone=False, lost=False, blocked=False, unprocessed=False):
        super().__init__(text)
        self.code, self.gone, self.lost, self.blocked, self.unprocessed = code, gone, lost, blocked, unprocessed


def explain(raw, code):
    try:
        e = json.loads(raw)
    except ValueError:
        return "", "YouTube answered with error %d." % code
    e = e if isinstance(e, dict) else {}
    if not isinstance(e.get("error"), dict):  # the sign-in service writes {"error": "invalid_grant", "error_description": ...}
        reason = str(e.get("error") or "")
        return reason, "Google answered: %s" % (e.get("error_description") or reason or "error %d" % code)
    e = e["error"]
    reason = str(((e.get("errors") or [{}])[0] or {}).get("reason") or "")
    text = re.sub(r"<[^>]+>", "", str(e.get("message") or ""))[:300]
    known = {
        "quotaExceeded": "YouTube's daily limit for this app is used up. It starts again at midnight Pacific time.",
        "uploadLimitExceeded": "Your channel can't take more uploads today. Try again tomorrow.",
        "youtubeSignupRequired": "This Google account has no YouTube channel yet. Create one on youtube.com, then connect again.",
        "accessNotConfigured": "“YouTube Data API v3” is not switched on in your Google project. Switch it on (step 1 in “API settings”), wait a minute and try again.",
        "invalidTitle": "YouTube does not accept this title.",
        "invalidDescription": "YouTube does not accept this description.",
        "invalidTags": "YouTube does not accept these tags.",
    }
    return reason, known.get(reason) or "YouTube answered: %s" % (text or "error %d" % code)


def ask(url, body=None, headers=None, method=None, timeout=60):
    """One request. Returns (status, headers, answer); 308 means "not everything has arrived yet"."""
    req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            try:
                answer = json.loads(raw) if raw else {}
            except ValueError:
                answer = {}
            return r.status, r.headers, answer
    except urllib.error.HTTPError as e:
        raw = e.read()
        if e.code == 308:
            return 308, e.headers, {}
        reason, text = explain(raw, e.code)
        raise Refused(text, e.code, gone=reason == "invalid_grant", lost=e.code >= 500)
    except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
        raise Refused("The connection to YouTube broke: %s" % (getattr(e, "reason", None) or e), lost=True)


def form(url, **fields):
    return ask(url, urllib.parse.urlencode(fields).encode(), {"Content-Type": "application/x-www-form-urlencoded"})[2]


def sign_in_address(client, back, state, verifier):
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return SIGN_IN + "?" + urllib.parse.urlencode({
        "client_id": client, "redirect_uri": back, "response_type": "code", "scope": " ".join(SCOPES), "state": state,
        "code_challenge": challenge, "code_challenge_method": "S256", "access_type": "offline", "prompt": "consent select_account"})


class Account:
    """The saved sign-in: {"client", "secret", "refresh", "channel", "channel_id"}."""

    def __init__(self, read, write, others=lambda: []):
        self.read_file, self.write_file = read, write
        self.others = others  # [(name, Account)] of the other series, which have accounts of their own
        self.lock = threading.RLock()
        self.waiting = {}  # state -> (verifier, address to come back to, time), while the person is on Google's page
        self.access, self.until = "", 0

    def own(self):
        try:
            saved = json.loads(self.read_file() or "{}")
        except ValueError:
            saved = {}
        return saved if isinstance(saved, dict) else {}

    def read(self):
        """What is saved here. The Google client is made only once, so without one the one of another series is used."""
        a = self.own()
        if not a.get("client"):
            there = next((x for x in (o.own() for _, o in self.others()) if x.get("client")), None)
            if there:
                a.update(client=there["client"], secret=there["secret"])
        return a

    def signed_out(self, *keep, **more):
        """What stays saved without a sign-in."""
        a = self.own()
        keys = () if any(o.own().get("client") == a.get("client") for _, o in self.others()) else ("client", "secret")
        return dict({k: a[k] for k in keys + keep if k in a}, **more)

    def write(self, saved):
        self.access, self.until = "", 0
        self.write_file(json.dumps(saved) if saved else "")

    def shown(self):
        """What the page may know."""
        a = self.read()
        return {"client": bool(a.get("client")), "connected": bool(a.get("refresh")), "channel": a.get("channel", ""), "again": bool(a.get("again")),
                "lent": bool(a.get("client")) and not self.own().get("client")}

    def save_client(self, client, secret):
        if not re.fullmatch(r"[\w-]{6,200}\.apps\.googleusercontent\.com", client):
            raise Refused("The client ID ends with .apps.googleusercontent.com. Copy the whole ID.")
        if not re.fullmatch(r"[\x21-\x7e]{10,200}", secret):
            raise Refused("Paste the client secret as well. Google shows it only once, when the client is made.")
        with self.lock:
            self.write({"client": client, "secret": secret})

    def begin(self, back):
        """The address of Google's page for signing in."""
        with self.lock:
            a = self.read()
            if not a.get("client"):
                raise Refused("Save the client ID and secret first.")
            state, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(48)
            self.waiting = {k: v for k, v in self.waiting.items() if time.time() - v[2] < 3600}
            self.waiting[state] = (verifier, back, time.time())
            return sign_in_address(a["client"], back, state, verifier)

    def finish(self, query):
        """The person comes back from Google with a code, which is traded for a lasting sign-in."""
        with self.lock:
            verifier, back, _ = self.waiting.pop(query.get("state", ""), (None, None, None))
            if not verifier:
                raise Refused("This sign-in is too old. Press “Connect YouTube” again.")
            if query.get("error"):
                raise Refused("YouTube was not connected, because Google's page was closed or access was not allowed.")
            a = self.read()
            got = form(TOKEN, client_id=a.get("client", ""), client_secret=a.get("secret", ""), code=query.get("code", ""),
                       code_verifier=verifier, grant_type="authorization_code", redirect_uri=back)
            if not set(SCOPES) <= set(str(got.get("scope", "")).split()):
                raise Refused("Google's page has a check mark for each permission. Connect again and tick both: uploading videos, and seeing your channel.")
            if not got.get("refresh_token") or not got.get("access_token"):
                raise Refused("Google did not give a lasting sign-in. Connect again.")
            items = ask(API + "channels?part=snippet&mine=true", headers={"Authorization": "Bearer " + got["access_token"]})[2].get("items")
            if not items:
                raise Refused("This Google account has no YouTube channel yet. Create one on youtube.com, then connect again.")
            for name, other in self.others():
                if other.own().get("channel_id") == str(items[0]["id"]):  # not cancelled at Google, because that could end the other sign-in too
                    raise Refused("Google opened the channel “%s”, which belongs to “%s”. Connect again and choose the channel of this series in Google's list."
                                  % (items[0]["snippet"]["title"], name))
            self.write({"client": a["client"], "secret": a["secret"], "refresh": got["refresh_token"],
                        "channel": str(items[0]["snippet"]["title"]), "channel_id": str(items[0]["id"])})
            self.access, self.until = got["access_token"], time.time() + int(got.get("expires_in", 3600)) - 300

    def disconnect(self):
        with self.lock:
            a = self.read()
            # Google may treat all channels of one person as one sign-in, so it is not cancelled there while another series needs it.
            if a.get("refresh") and not any(o.own().get("refresh") and o.own().get("client") == a["client"] for _, o in self.others()):
                try:
                    form(REVOKE, token=a["refresh"])
                except Refused:
                    pass  # it may be cancelled already; the copy here goes either way
            self.write(self.signed_out())

    def forget(self):
        self.disconnect()
        self.write({})

    def headers(self, **more):
        """A fresh pass for one request; the lasting sign-in stays in the file."""
        with self.lock:
            a = self.read()
            if not a.get("refresh"):
                raise Refused("Connect YouTube first.", gone=True)
            if time.time() > self.until:
                try:
                    got = form(TOKEN, client_id=a["client"], client_secret=a["secret"], refresh_token=a["refresh"], grant_type="refresh_token")
                except Refused as e:
                    if not e.gone:
                        raise
                    self.write(self.signed_out("channel", "channel_id", again=True))
                    raise Refused("Google ended the sign-in. Press “Connect YouTube” once more.", gone=True)
                self.access, self.until = got["access_token"], time.time() + int(got.get("expires_in", 3600)) - 300
            return dict({"Authorization": "Bearer " + self.access}, **more)


def video_body(title, description, tags, privacy):
    plain = lambda text: re.sub(r"[<>]", "", text).strip()  # YouTube refuses these two signs
    return {"snippet": {"title": plain(title), "description": plain(description), "categoryId": CATEGORY,
                        "tags": [t for t in (plain(x) for x in tags.split(",")) if t]},
            "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": False, "containsSyntheticMedia": True}}


def begin_upload(account, body, size):
    """Announces the video. Returns the address where its bytes go; nothing is on the channel until all of them arrived."""
    _, headers, _ = ask(UPLOAD + "videos?uploadType=resumable&part=snippet,status", json.dumps(body).encode(), account.headers(**{
        "Content-Type": "application/json; charset=UTF-8", "X-Upload-Content-Length": str(size), "X-Upload-Content-Type": "video/mp4"}))
    address = headers.get("Location") or ""
    where = urllib.parse.urlsplit(address)
    if not STAND_IN and (where.scheme != "https" or not (where.hostname or "").endswith(".googleapis.com")):
        raise Refused("YouTube answered with an unexpected address.")
    return address


class Counted:
    """A file that tells how much of it was read, so that the page can show it."""
    def __init__(self, f, start, told):
        self.f, self.at, self.told = f, start, told

    def read(self, n=-1):
        piece = self.f.read(min(n, 1 << 16) if n > 0 else n)
        self.at += len(piece)
        self.told(self.at)
        return piece


def arrived(account, address, size):
    """(the video if YouTube has all of it, else None; how many bytes it has)."""
    status, headers, answer = ask(address, b"", account.headers(**{"Content-Range": "bytes */%d" % size}), "PUT")
    if status == 308:
        m = re.fullmatch(r"bytes=0-(\d+)", headers.get("Range") or "")
        return None, int(m.group(1)) + 1 if m else 0
    return answer, size


def send(account, address, path, told):
    """Uploads the file to that address and returns the new video. Goes on where it stopped when the connection breaks."""
    size, wait = path.stat().st_size, 0
    while True:
        try:
            video, at = arrived(account, address, size)
            if video is None:
                with open(path, "rb") as f:
                    f.seek(at)
                    headers = account.headers(**{"Content-Type": "video/mp4", "Content-Length": str(size - at)})
                    if at:
                        headers["Content-Range"] = "bytes %d-%d/%d" % (at, size - 1, size)
                    status, _, video = ask(address, Counted(f, at, told), headers, "PUT", timeout=300)
                if status == 308:
                    raise Refused("YouTube did not get the whole video.", lost=True)
            if not video.get("id"):
                raise Refused("YouTube took the video, but did not say where it is. Look in YouTube Studio before you post it again.")
            return video
        except Refused as e:
            if not e.lost or wait > 60:
                raise
            wait = wait * 2 or (1 if STAND_IN else 4)
            time.sleep(wait)


def look(account, video):
    """{"privacy", "processing"} of a video on the channel, or None if it is not there any more."""
    items = ask(API + "videos?" + urllib.parse.urlencode({"part": "status,processingDetails", "id": video}), headers=account.headers())[2].get("items")
    if not items:
        return None
    return {"privacy": items[0].get("status", {}).get("privacyStatus"), "processing": items[0].get("processingDetails", {}).get("processingStatus")}


def set_cover(account, video, picture):
    ask(UPLOAD + "thumbnails/set?" + urllib.parse.urlencode({"videoId": video}), picture, account.headers(**{"Content-Type": "image/jpeg"}), timeout=120)
