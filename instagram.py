"""Everything that talks to Instagram: signing in through Facebook, and publishing a video as a reel.

Instagram takes a file from this computer only for a professional account (creator or business) that is linked to a
Facebook Page, and only from an app that the person made at Meta. Signing in happens on Facebook's page. What Facebook
hands out is kept in data/key-instagram, next to the other keys, and is never shown on the page or put in a message.
"""

import calendar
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

from youtube import Counted, Refused

STAND_IN = os.environ.get("TEST_META")  # a local copy of Meta's answers, for tests
VERSION = "v26.0"
SIGN_IN = STAND_IN + "/dialog" if STAND_IN else "https://www.facebook.com/%s/dialog/oauth" % VERSION
GRAPH = (STAND_IN or "https://graph.facebook.com") + "/%s/" % VERSION
UPLOAD = (STAND_IN or "https://rupload.facebook.com") + "/ig-api-upload/%s/" % VERSION
# Publishing needs the first two. The others tell which Page the account belongs to, also if a business owns the Page.
SCOPES = ("instagram_basic", "instagram_content_publish", "pages_show_list", "pages_read_engagement", "business_management")


def ask(url, headers=None, body=None, timeout=60, **fields):
    """One request; fields go into the address, or into the body of a POST when body is True."""
    data = body if body is not True else urllib.parse.urlencode(fields).encode()
    if fields and body is not True:
        url += "?" + urllib.parse.urlencode(fields)
    req = urllib.request.Request(url, data=data, headers=headers or {}, method="GET" if body is None else "POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            answer = json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            answer = json.loads(raw)
        except ValueError:
            answer = {}
        answer = answer if isinstance(answer, dict) else {}
        problem = answer.get("error") if isinstance(answer.get("error"), dict) else answer.get("debug_info") if isinstance(answer.get("debug_info"), dict) else {}
        text = str(problem.get("error_user_msg") or problem.get("message") or "error %d" % e.code)[:300]
        if problem.get("code") == 190:
            raise Refused("Facebook ended the sign-in. Press “Connect Instagram” once more.", e.code, gone=True)
        if problem.get("error_subcode") == 2207042:
            raise Refused("Instagram's limit for posts from apps in one day is used up. Try again tomorrow.", e.code)
        raise Refused("Instagram answered: " + text, e.code, lost=e.code >= 500 or bool(problem.get("is_transient")))
    except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError) as e:
        raise Refused("The connection to Instagram broke: %s" % (getattr(e, "reason", None) or type(e).__name__), lost=True)
    return answer if isinstance(answer, dict) else {}


class Account:
    """The saved sign-in: {"client", "secret", "token" of the Page, "id" of the Instagram account, "channel" = its name}."""

    def __init__(self, read, write):
        self.read_file, self.write_file = read, write
        self.lock = threading.RLock()
        self.waiting = {}  # state -> (address to come back to, time), while the person is on Facebook's page

    def read(self):
        try:
            saved = json.loads(self.read_file() or "{}")
        except ValueError:
            saved = {}
        return saved if isinstance(saved, dict) else {}

    def write(self, saved):
        self.write_file(json.dumps(saved) if saved else "")

    def shown(self):
        """What the page may know."""
        a = self.read()
        return {"client": bool(a.get("client")), "connected": bool(a.get("token")), "channel": a.get("channel", ""), "again": bool(a.get("again"))}

    def save_client(self, client, secret):
        if not re.fullmatch(r"\d{8,25}", client):
            raise Refused("The app ID is a long number. Copy it from “App settings”, “Basic”.")
        if not re.fullmatch(r"[0-9a-fA-F]{32}", secret):
            raise Refused("The app secret has 32 letters and digits. Press “Show” next to it at Meta, then copy it.")
        with self.lock:
            self.write({"client": client, "secret": secret})

    def begin(self, port):
        with self.lock:
            a = self.read()
            if not a.get("client"):
                raise Refused("Save the app ID and secret first.")
            state, back = "ig-" + secrets.token_urlsafe(24), "http://localhost:%d/" % port  # Meta knows only this name for one's own computer
            self.waiting = {k: v for k, v in self.waiting.items() if time.time() - v[1] < 3600}
            self.waiting[state] = (back, time.time())
            return SIGN_IN + "?" + urllib.parse.urlencode({"client_id": a["client"], "redirect_uri": back, "state": state, "response_type": "code",
                                                           "scope": ",".join(SCOPES), "auth_type": "rerequest"})

    def finish(self, query):
        """The person comes back from Facebook with a code, which is traded for the lasting pass of their Page."""
        with self.lock:
            back, _ = self.waiting.pop(query.get("state", ""), (None, None))
            if not back:
                raise Refused("This sign-in is too old. Press “Connect Instagram” again.")
            if query.get("error") or not query.get("code"):
                raise Refused("Instagram was not connected, because Facebook's page was closed or access was not allowed.")
            a = self.read()
            who = {"client_id": a.get("client", ""), "client_secret": a.get("secret", "")}
            short = ask(GRAPH + "oauth/access_token", redirect_uri=back, code=query["code"], **who).get("access_token", "")
            token = ask(GRAPH + "oauth/access_token", grant_type="fb_exchange_token", fb_exchange_token=short, **who).get("access_token", "")
            headers = {"Authorization": "Bearer " + token}
            given = {x.get("permission") for x in ask(GRAPH + "me/permissions", headers).get("data", []) if x.get("status") == "granted"}
            if not set(SCOPES[:3]) <= given:
                raise Refused("Facebook did not give all permissions the app needs. In your Meta app, press “Add all required permissions”, then connect again and allow everything.")
            pages = ask(GRAPH + "me/accounts", headers, fields="name,access_token,instagram_business_account{id,username}", limit=100).get("data", [])
            if not pages:
                raise Refused("Facebook showed no Page. Connect again, and choose the Page that is linked to your Instagram.")
            found = [p for p in pages if p.get("instagram_business_account") and p.get("access_token")]
            if not found:
                raise Refused("The Page “%s” has no Instagram account linked to it. Instagram also has to be a creator or business account. "
                              "Link them in the settings of the Page, then connect again." % pages[0].get("name", ""))
            page, ig = found[0], found[0]["instagram_business_account"]
            self.write({"client": a["client"], "secret": a["secret"], "token": page["access_token"], "id": str(ig["id"]), "channel": "@" + str(ig.get("username") or "")})
            return len(found)

    def disconnect(self):
        with self.lock:
            a = self.read()
            self.write({k: a[k] for k in ("client", "secret") if k in a})

    def forget(self):
        self.write({})

    def call(self, path, body=None, **fields):
        a = self.read()
        if not a.get("token"):
            raise Refused("Connect Instagram first.", gone=True)
        try:
            return ask(GRAPH + path.format(me=a["id"]), {"Authorization": "Bearer " + a["token"]}, body, **fields)
        except Refused as e:
            if e.gone:
                with self.lock:
                    self.write(dict({k: a[k] for k in ("client", "secret", "channel")}, again=True))
            raise


def begin(account, caption, moment):
    """Announces a reel. Returns its number; nothing can be seen on Instagram until publish()."""
    made = account.call("{me}/media", True, media_type="REELS", upload_type="resumable", caption=caption, share_to_feed="true",
                        is_ai_generated="true", thumb_offset=moment)
    if not made.get("id"):
        raise Refused("Instagram did not start the upload.")
    return str(made["id"])


def state_of(account, number):
    """What Instagram says about an announced reel: IN_PROGRESS, FINISHED (ready to publish), PUBLISHED, ERROR or EXPIRED."""
    return account.call(number, fields="status_code,status,video_status")


def send(account, number, path, told):
    """Uploads the file and waits until Instagram has processed it. Goes on where it stopped when the connection breaks."""
    size, wait, tries, sent = path.stat().st_size, 0, 0, False
    began = time.time()
    while True:
        try:
            now = state_of(account, number)
            if now.get("status_code") in ("FINISHED", "PUBLISHED"):
                return now["status_code"]
            if now.get("status_code") in ("ERROR", "EXPIRED"):
                raise Refused("Instagram could not use the video. %s" % str(now.get("status") or "")[:300], 410)
            phase = (now.get("video_status") or {}).get("uploading_phase") or {}
            at = int(phase.get("bytes_transferred") or 0)
            if not sent and at < size and phase.get("status") != "complete":
                with open(path, "rb") as f:
                    f.seek(at)
                    ask(UPLOAD + number, {"Authorization": "OAuth " + account.read().get("token", ""), "offset": str(at), "file_size": str(size),
                                          "Content-Type": "application/octet-stream", "Content-Length": str(size - at)}, Counted(f, at, told), timeout=300)
                sent, wait = True, 0
            if time.time() - began > 1800:
                raise Refused("Instagram is still working on the video after half an hour. Press the button again later; the app goes on from here.")
            time.sleep(0.3 if STAND_IN else 5)
        except Refused as e:
            tries += 1
            if not e.lost or tries > 6:
                raise
            wait = min(60, wait * 2 or (0.5 if STAND_IN else 4))
            time.sleep(wait)


def publish(account, number):
    """Makes the reel public. If the answer gets lost, Instagram is asked what happened instead of publishing again."""
    try:
        return str(account.call("{me}/media_publish", True, timeout=180, creation_id=number).get("id") or "")
    except Refused as e:
        if not e.lost:
            raise
        for _ in range(6):
            time.sleep(0.3 if STAND_IN else 10)
            try:
                if state_of(account, number).get("status_code") == "PUBLISHED":
                    return ""
            except Refused as again:
                if not again.lost:
                    raise
        raise Refused("The connection broke while Instagram was publishing. Look at your profile. If the reel is not there, press the button again: "
                      "the app asks Instagram first, so it can't post it twice.", lost=True)


def find(account, media, caption, since):
    """{"id", "link"} of the reel that was just published. Without its number, it is looked up among the newest posts."""
    try:
        if media:
            x = account.call(media, fields="id,permalink")
            return {"id": media, "link": x.get("permalink") or ""}
        for x in account.call("{me}/media", fields="id,permalink,caption,timestamp", limit=5).get("data", []):
            when = time.strptime(str(x.get("timestamp"))[:19], "%Y-%m-%dT%H:%M:%S")
            if (x.get("caption") or "").strip() == caption.strip() and calendar.timegm(when) > since - 300:
                return {"id": str(x["id"]), "link": x.get("permalink") or ""}
    except (Refused, ValueError):
        pass  # it is published; only the link is missing
    return {"id": media, "link": ""}
