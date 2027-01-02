"""Everything that talks to Instagram: signing in through Facebook, and publishing a video as a reel.

Instagram takes a file from this computer only for a professional account (creator or business) that is linked to a
Facebook Page or belongs to a business portfolio, and only from an app that the person made at Meta. Signing in happens on Facebook's page. What Facebook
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
        numbers = ", ".join("%s %s" % (name, re.sub(r"[^\w-]", "", str(problem[key]))[:40]) for name, key in
                            (("code", "code"), ("subcode", "error_subcode"), ("type", "type"), ("trace", "fbtrace_id")) if problem.get(key))
        numbers = " (Meta's %s)" % numbers if numbers else ""
        if problem.get("error_subcode") == 5258005 or re.search(r"api access (is )?blocked|cannot call api for app", str(problem.get("message")), re.I):
            # Meta does this to an app or to the person behind it. The video, the caption and the sign-in have nothing to do with it.
            raise Refused("Meta has blocked your Meta app or your Facebook account for now, so the app can't post. Your video is fine. Open developers.facebook.com/apps "
                          "and facebook.com, and look for a notice that asks you to confirm something. Do that first, then post again." + numbers, e.code, blocked=True)
        if problem.get("error_subcode") == 2207042:
            raise Refused("Instagram's limit for posts from apps in one day is used up. Try again tomorrow.", e.code)
        if problem.get("type") == "ProcessingFailedError":
            # The video arrived, and Meta's server gave up while it looked at it. That happens to good files too, mostly to longer ones, and
            # the same file often goes through when it is sent again.
            raise Refused("Instagram could not process the video this time. Nothing was posted, and your video is fine. Try again later, or download it and post it by hand." + numbers,
                          e.code, unprocessed=True)
        raise Refused("Instagram answered: " + text + numbers, e.code, lost=e.code >= 500 or bool(problem.get("is_transient")))
    except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError) as e:
        raise Refused("The connection to Instagram broke: %s" % (getattr(e, "reason", None) or type(e).__name__), lost=True)
    return answer if isinstance(answer, dict) else {}


def without_page(token, who):
    """The Instagram accounts ({"id", "username"}) that a token opens by itself, wherever Meta lists them."""
    headers, numbers = {"Authorization": "Bearer " + token}, []

    def look(path, take, headers=headers, **fields):
        try:
            numbers.extend(str(x) for x in take(ask(GRAPH + path, headers, **fields)))
        except (Refused, AttributeError, KeyError, TypeError):
            pass  # not every kind of token may ask everywhere

    look("me/assigned_instagram_accounts", lambda r: [x["id"] for x in r.get("data", [])], limit=100)
    if who.get("client_secret"):
        look("debug_token", lambda r: [n for x in r["data"].get("granular_scopes", []) if x.get("scope") in SCOPES[:2] for n in x.get("target_ids") or []],
             {"Authorization": "Bearer %s|%s" % (who["client_id"], who["client_secret"])}, input_token=token)
    look("me/businesses", lambda r: [x["id"] for b in r.get("data", []) for x in (b.get("owned_instagram_accounts") or {}).get("data", [])],
         fields="owned_instagram_accounts{id}", limit=50)
    found = []
    for n in dict.fromkeys(numbers):
        try:
            ig = ask(GRAPH + n, headers, fields="id,username")
        except Refused:
            continue
        if ig.get("id") and ig.get("username") and ig["id"] not in [x["id"] for x in found]:
            found.append(ig)
    return found


class Account:
    """The saved sign-in: {"client", "secret", "token" of the Page or account, "id" of the Instagram account, "channel" = its name}."""

    def __init__(self, read, write, others=lambda: []):
        self.read_file, self.write_file = read, write
        self.others = others  # [(name, Account)] of the other series, which have accounts of their own
        self.lock = threading.RLock()
        self.waiting = {}  # state -> (address to come back to, time), while the person is on Facebook's page
        self.choices = {}  # state -> [(token, account)], when Facebook shows more than one

    def own(self):
        try:
            saved = json.loads(self.read_file() or "{}")
        except ValueError:
            saved = {}
        return saved if isinstance(saved, dict) else {}

    def read(self):
        """What is saved here. The Meta app is made only once, so without one the one of another series is used."""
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
        self.write_file(json.dumps(saved) if saved else "")

    def shown(self):
        """What the page may know."""
        a = self.read()
        return {"client": bool(a.get("client")), "connected": bool(a.get("token")), "channel": a.get("channel", ""), "again": bool(a.get("again")),
                "lent": bool(a.get("client")) and not self.own().get("client")}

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
        """The person comes back from Facebook with a code, which is traded for the lasting pass of their Page. Returns what the
        person should still know or do: {"choose": [(number, name)], "lost": [(series, account)]}."""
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
            found = [(p["access_token"], p["instagram_business_account"]) for p in pages if p.get("instagram_business_account") and p.get("access_token")]
            # Without a link to a Page, the account can still be among those the person ticked, or in their business portfolio.
            found = found or [(token, ig) for ig in without_page(token, who)]
            if not found and not any(o.own().get("token") for _, o in self.others()):
                try:  # so that Facebook asks for everything afresh next time, instead of repeating what was ticked now
                    ask(GRAPH + "me/permissions?method=delete", headers, True)
                except Refused:
                    pass
            if not found:
                raise Refused(("Facebook let the app see the Page “%s”, but no Instagram account. " % pages[0].get("name", "") if pages else "Facebook showed the app no Page and no Instagram account. ")
                              + "Either the account was not ticked in Facebook's window, or it is not linked to the Page itself: a link to your own Facebook profile does not count. "
                                "Open facebook.com, switch to the Page, and look in “Settings”, “Linked accounts”, “Instagram”. Then connect again and tick both.")
            # One person has one permission for the whole app. A new choice replaces the last one, so an account that was not ticked now is cut off.
            taken, lost = {}, []
            for name, other in self.others():
                there = other.own()
                if not there.get("id"):
                    continue
                taken[there["id"]] = name
                fresh = next((t for t, ig in found if str(ig["id"]) == there["id"]), None)
                try:
                    if there.get("token"):
                        ask(GRAPH + there["id"], {"Authorization": "Bearer " + there["token"]}, fields="id")
                        continue
                except Refused as e:
                    if not e.gone:
                        continue
                if fresh:
                    other.keep(there, fresh, {"id": there["id"], "username": there.get("channel", "").lstrip("@")})
                elif there.get("token"):
                    lost.append((name, there.get("channel", "")))
            free = self.free(found)
            same = [x for x in free if str(x[1]["id"]) == a.get("id")]
            if len(same or free) > 1:
                self.choices = {query["state"]: free}
                return {"choose": [(str(ig["id"]), "@" + str(ig.get("username") or ig["id"])) for _, ig in free], "lost": lost}
            self.keep(a, *(same or free)[0])
            return {"choose": [], "lost": lost}

    def free(self, found):
        """Those of the accounts that no other series has."""
        taken = {o.own().get("id"): (name, o.own().get("channel", "")) for name, o in self.others()}
        free = [x for x in found if str(x[1]["id"]) not in taken]
        if not free:
            name, channel = taken[str(found[0][1]["id"])]
            raise Refused("Facebook showed only “%s”, which belongs to “%s”. Link the Instagram account of this series to its own Facebook Page first. "
                          "Then connect again and tick both Pages and both Instagram accounts." % (channel, name))
        return free

    def choose(self, state, number):
        with self.lock:
            found = next((x for x in self.choices.get(state, []) if str(x[1]["id"]) == number), None)
            if not found:
                raise Refused("This sign-in is too old. Press “Connect Instagram” again.")
            self.keep(self.read(), *self.free([found])[0])
            self.choices = {}

    def keep(self, a, token, ig):
        self.write(dict({k: a[k] for k in ("client", "secret") if k in a}, token=token, id=str(ig["id"]), channel="@" + str(ig.get("username") or "")))

    def use_token(self, token):
        """A token made on Meta's own page (“Generate token”), which needs no Page and no sign-in from here."""
        if token.startswith("IG"):
            raise Refused("This token is from “API setup with Instagram login”, which can't send files from a computer. Make one under “API setup with Unified login”.")
        if not re.fullmatch(r"[A-Za-z0-9_|-]{40,1000}", token):
            raise Refused("This does not look like an access token. It is one long line of letters and digits that starts with EAA.")
        with self.lock:
            a = self.read()
            given = {x.get("permission") for x in ask(GRAPH + "me/permissions", {"Authorization": "Bearer " + token}).get("data", []) if x.get("status") == "granted"}
            if not set(SCOPES[:2]) <= given:
                raise Refused("This token is not allowed to publish. Add instagram_basic and instagram_content_publish to the configuration at Meta, then make a new token.")
            found = without_page(token, {"client_id": a.get("client", ""), "client_secret": a.get("secret", "")})
            if not found:
                raise Refused("This token opens no Instagram account. Make a new one, and tick your Instagram account while you do.")
            self.keep(a, token, self.free([(token, ig) for ig in found])[0][1])

    def disconnect(self):
        with self.lock:
            self.write(self.signed_out())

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
                    self.write(self.signed_out("channel", "id", again=True))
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
    size, wait, tries, sent, refused, until = path.stat().st_size, 0, 0, False, 0, 0
    began, quick = time.time(), STAND_IN and 20
    while True:
        try:
            now = state_of(account, number)
            if now.get("status_code") in ("FINISHED", "PUBLISHED"):
                return now["status_code"]
            if now.get("status_code") in ("ERROR", "EXPIRED"):
                raise Refused("Instagram could not use the video. %s" % str(now.get("status") or "")[:300], 410)
            phase = (now.get("video_status") or {}).get("uploading_phase") or {}
            at = int(phase.get("bytes_transferred") or 0)
            if refused and not sent:  # Meta may go on with it after all; if not, the same file is sent once more from the start
                busy = ((now.get("video_status") or {}).get("processing_phase") or {}).get("status") == "in_progress"
                if time.time() < until + (240 if busy else 0) / (quick or 1):
                    time.sleep(0.3 if STAND_IN else 5)
                    continue
                at, phase = 0, {}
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
            if e.unprocessed and refused < 1:
                refused, sent, until = refused + 1, False, time.time() + 20 / (quick or 1)
                continue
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
