# One Minute

Turns a storyboard into one video: 45 seconds in one continuous take, or longer in joined parts. It runs on your own computer.

## Start (Mac)

1. Keep these files together in one folder.
2. Open Terminal, type `bash ` (with a space), drag `start.command` into the window and press Return.
3. The page opens at http://127.0.0.1:8632. It needs Python 3. Everything else is fetched the first time, which takes a few minutes.

It starts in practice mode, which makes colored test video for free. To make real video, click
"API settings", choose the service that films and paste its key. The keys work for all videos:

- **Kling, direct** (keys: https://kling.ai/dev/api-key). Kling opens 4.5 Preview to selected developers only.
  Check that your account has it before you add money, because Kling does not refund balance.
- **fal.ai** (keys: https://fal.ai/dashboard/keys). The same model, billed through fal.ai.
- **Anthropic** (keys: https://platform.claude.com/settings/keys). Optional: Claude suggests cover texts, writes the texts for your posts and splits scenarios.

## The timeline

A video has three pages: "People and look", "Timeline" and "Subtitles and post". The timeline shows the film in the order it is seen, one
block for each scene, as wide as the scene is long. Blocks of one color are filmed in one go. A flashback, or anything else that is cut into
a take, sits above it. Dashed blocks are not filmed yet, the others show their picture.

Press a block to open its scene. Drag it to move it. Before filming that changes the script, afterwards only the cut, for free. Press the
time scale to play the film from there.

## Several videos

Each video has its own script, character and takes, and several can be filmed at the same time.
"New video" starts an empty one. "Copy this one" keeps the script and the character picture.
The number of videos your account may film at once is set by the video service.

## How it works

1. **Main character.** One picture, made for you or your own. The whole video uses it, so the person stays the same.
2. **Draft.** Kling 4.5 Preview films up to 45 seconds in one continuous take, in 480p.
3. **1080p.** When you like a draft, the same take is made in 1080p. The service that made the draft has to do this.
   The app shows the price and asks before it orders this.

You select the length. Up to 45 seconds is one take, unless you choose the parts yourself. A longer video is
split for you into as few parts as possible, of similar length, cut where neighbouring scenes have least in
common, then joined with ffmpeg. Clothes stay the same, but objects can
differ between parts, so describe them the same way in each part.

Prices of Kling in December 2026 are the same on both services: drafts $0.066 per second, 1080p $0.246 per second.
45 seconds is about $2.97 as a draft and $11.07 more in 1080p.

## Other video models

"Video model" under "People and look" chooses who films. Characters and outfits are still made by the same picture models as before, and the
scenes, places and outfits stay as they are. All but Kling need a key from fal.ai. Prices are from December 2026:

| Model | Longest take | Size | Price per second |
|---|---|---|---|
| Kling 4.5 Preview | 45 s | 480p draft, then 1080p | $0.066, then $0.246 |
| HappyWan | 45 s | 720p | $0.10 (half until January 13, 2027, says fal.ai) |
| MiniMax H3, open | 15 s | 768p | $0.06, and $0.08 for each picture after the fifth |
| LTX-2.5, open | 20 s | 720p | $0.09, and $0.063 for the first picture of a take |
| Wan 3.0 | 30 s | 720p | $0.10 |
| Seedance 2.5 | 30 s | 480p | about $0.22 |

"Open" means that anybody can download the model, under the license of its maker. LTX-2.5 takes no pictures of people and places. The app first
makes the picture that a take begins with, from your pictures, and LTX-2.5 films on from there. Faces that come later can differ.

**One scene with another model.** Open a scene and choose "Who films this scene". If the scene shares a take with others, "Film only this scene"
films it once more by itself. The model gets a picture of the scene from the take, so that the room stays the same, and the film shows the new
version. The take is not changed, and you can go back to it under the timeline. If the scene is a take by itself, the model you choose films it.

A model with shorter takes films a video in more parts. What each model filmed is kept and comes back when you choose that model again.
"Compare takes" plays two of them side by side. Orders above $5 are confirmed first. A scene can't be longer than the longest take.

## Versions

Filming or joining again never replaces what you had. Every draft and joined film stays in a list beside the video, and one press makes
it the current one, together with its 1080p version. If a draft was filmed with other parts, the parts change back with it.
The list also shows until when a draft can be remade in 1080p: with fal.ai that is one hour after filming.

## The first moment

The video model films on from one picture that holds all reference pictures side by side, so a take often opens with them.
The app finds where the action begins and starts the take there. New drafts are cut by themselves once the speech model for subtitles is
there; for earlier ones press "Cut the opening pictures". You can set the start yourself or show the whole take again. It is free, the
whole take is kept, and speech is never cut off: if somebody speaks early, the first picture waits for the words. Subtitles and the cover move along. After cutting a part
of a longer film, the parts are joined again.

## A whole scenario at once

"Add a scenario" takes pasted text, a Word file or a text file. Headings such as "Scene 1 — Title" or
"00–06 sec — Kitchen, morning" become the scenes. Text without headings is split by paragraphs, or by Claude if you saved an Anthropic key.
A name before a quote says who speaks, "Voiceover:" is heard without moving lips, and "End caption:" is put on
the video by the app in step 3.

## Director's note

Under "People and look" you can write what only you know about the characters of a video: who is hiding something, who will turn out bad, why somebody
hesitates. With an Anthropic key, Claude turns the note into what the actors show: looks, pauses, tone of voice. You see these directions and can
change them. Only they go to the video model, each person's line to the takes that person is in. The note itself doesn't, because a video model
shows whatever it is told. It is also left out of the texts for posts and covers.

A note can stand in the scenario too, as a part that begins with "Director's note:". The next video of a series can take over the last note.

## Series

A series holds videos that share people, places and things. Every video belongs to one, and "+ New series" starts another.
The list on the left shows the videos of the open series; press one to open it. In a narrow window the list is behind the "Episodes" button.
Tick "Instagram" or "YouTube" under a video once you have published it there. A public post from the app ticks it by itself. "Show" above the
list leaves only the videos that are unpublished (on neither), not on Instagram, not on YouTube, or missing on one or both. "×" takes a video
out of the list. Nothing is deleted: "Show", "Removed" lists it with "Bring back", and videos that use its clips keep them. A new video
keeps the main character, the look and the shape of the one you have open. "Someone from this series" makes any of its people the main character.

- **People.** They are used in every scene that names them. When a scenario brings somebody new, the app asks whether they will appear
  again and whether to make an avatar. Without an Anthropic key it notices people who have lines (Name: "words"). With one,
  Claude also finds people who say nothing and suggests how they look, for about a cent.
- **Clothes.** The model copies everything in a picture, also a coat or sunglasses. To dress somebody differently in one video,
  fill in "Clothes in this video" there. Their avatar stays as it is. The app can then make a picture of the same person in these
  clothes for about 6 cents (with fal.ai: Google's Nano Banana 2.1). It always starts from the avatar, so the face does not drift. Nothing is filmed
  with it before you approve it. Approved outfits are saved with the person, for free use in later videos.
  When you change clothes, the ones in the person's description, such as "a camel wool coat", are left out of what the model reads.
- **Clothes in single scenes.** Each scene lists who is in it. For everybody there you can choose a saved outfit, or keep what they wear in
  the whole video. "Keep for some scenes" saves a new outfit without changing the rest of the video. You can also use your own picture of
  somebody in other clothes. The model only gets the pictures that a part needs. Where somebody changes clothes, the app starts a new
  part, because two pictures of one person in one take get mixed up. If you choose the parts yourself, it asks you to do that.
- **Recap.** "Begin with a recap" under "Start from the last picture of" plays the last seconds of the previous video first, for free. The picture
  for the model still goes to the first scene that is filmed.
- **One room, one take.** Scenes in the same room are filmed in one go, also when a flashback comes between them. A scene with "flashback"
  in its title is filmed apart, and the app cuts it in at the right place. You can decide this yourself: every scene shows what is "Filmed in
  one take" with it. Tick a scene to film it in that take, or untick it to film it on its own, also after filming. The film keeps what is
  there until the new take is filmed.
- **What the yellow button films.** Above the timeline, every take is listed with the names of its scenes, its length and its price. Takes that
  are new or changed are ticked. Tick what you want to film again, also if nothing changed. The scenes that will be filmed are marked in the timeline.
- **Animals.** A scenario that introduces an animal, such as "Rex, a grey terrier", leads to the same question as a new person. With a
  picture it stays the same animal in every take.
- **Flashbacks and other cuts.** The timeline shows the pieces of the film in order, and below it is everything that was filmed for the
  video, older takes too. To put another clip inside a scene, stop the film at that moment and press "+ Clip", or drag it there. The talk
  can go on while the clip is seen, or the film waits and the clip plays with its own sound. "+ Clip" also puts it between two scenes.
  Pieces can be moved, shortened, divided and taken out. All of it is free and can be undone, and the film joins itself after each change.
- Instagram sometimes gives up on a video after all of it has arrived ("ProcessingFailedError"). The app then sends it again by itself, a few times.
Nothing is published before Instagram says that the video is ready, so it can't be posted twice.

**Several series.** Each series has its own people, places, things, outfits, clips, end screen and episode numbers. "Add a scenario" asks
  which series the script is for. Each series also has its own YouTube channel and Instagram account.
- **Creatures.** A dragon, a griffin or a wolf gets a picture of its whole body and stays the same creature in every take, like an animal.
- **Backups.** Before the first change of a day, the scripts and settings are copied to `data/backups`, for two weeks. Videos are not copied.
- **Seasons.** If the name of a video begins with "Season 2, Episode 3", both descriptions say so on a line before the hashtags, and the
  YouTube title ends with "S2 E3". A new script without a season in its name gets the number after the last one. You can change all of it.
- **The next episode in the same setup.** "Next episode from the last picture" makes a new video that goes on where the open one ends: same
  room, places and clothes. Any video can also start from another one under "People and look", and from an earlier moment if the last picture
  is dark or blurred. The model gets the picture as a guide for the first shot, so expect a close match rather than the same frame.
- **Places.** Scenes with the name of a place in their title use its picture. You can also choose the place for each scene.
  Up to five pictures from different angles help the model keep a room the same.
- **Versions.** Open a scene to see everything that was filmed of it as small videos. The newest one is in the film. Press "Use this one" for
  another. If several scenes were filmed in one take, "Use in this scene" changes only the open scene. The film is joined again for free.
- **Photos of real people.** Next to your own photo of somebody you can add four more ("+ Photos", in the scene): from the front, from the side,
  with a smile, in other light. Press × to take one away. The photos then decide the face, the hair, the build and the age, and the text only adds clothes and what
  the photos do not show. Use photos of people who agreed to it. Takes that are filmed already stay valid. New photos count from the next filming.
- **Things**, such as a bag that has to look the same in every video. A scene uses a thing that its text names. If the thing belongs
  to somebody, one word is enough when they are in the scene: "Dana puts down the bag". You can switch it for each scene.

One take can use nine pictures, counting the main character. Everybody, every place and every thing gets one first, and more photos and other angles
fill what is left. The page shows the count and says what did not fit. Pictures need at least 300 pixels on each side. A new avatar does not change videos that are already filmed with their main character.

## Subtitles, end screen, cover picture and texts

They are on the page "Subtitles and post" when a video is finished (filmed in one take, or joined).

- **English subtitles.** The speech is turned into text on your computer, for free, by NVIDIA Parakeet TDT 0.6B v2
  (CC-BY-4.0), run with sherpa-onnx. The first time it downloads about 480 MB. You can correct the lines. The
  video without subtitles is kept.
- **End screen**, 3 seconds after the video, such as "To be continued…". The text is set once for the series. A video can
  have another text or none. The app adds it by itself, for free, and keeps the video without it.
- **Cover picture**, 1080 x 1920 for a vertical video: a moment from the video with your text on it. The text stays inside the part that
  Instagram's profile grid shows. With an Anthropic key (https://platform.claude.com/settings/keys) Claude can suggest
  texts. That sends the script, the subtitles and 12 stills to Anthropic and costs a few cents.
- **Texts for your post**, written by Claude with your Anthropic key: a caption with up to 5 hashtags for Instagram, and a title,
  description and tags for YouTube. You can change them, and the page counts characters the way each platform does. Writing
  sends the script, the subtitles and the cover text to Anthropic and costs a few cents. The previous texts can be brought back.
- **Post to YouTube.** The button sends the finished video with its title, description, tags and cover to your channel: private,
  unlisted or public. Nothing is posted without pressing it. The app marks the video as made with AI, as YouTube asks, and as not made for
  kids. If the connection breaks, it goes on where it stopped. YouTube takes own covers only from channels confirmed with a phone number.

  Set it up once in "API settings", with the Google account of your channel:
  1. In https://console.cloud.google.com/apis/library/youtube.googleapis.com make a project and switch on "YouTube Data API v3". It is free.
  2. In https://console.cloud.google.com/auth/overview/personal create a client for personal use in the same project (type "Desktop app").
  3. Paste its client ID and secret into the app, press "Connect YouTube", choose the channel and allow both permissions.

  With an ordinary project in "Testing" instead of a personal one, Google ends the sign-in every 7 days, and you connect again.
- **Post to Instagram.** The button publishes the finished video as a reel with your caption, marked as made with AI. Instagram has no private
  posts, so everyone sees it at once. Instagram takes a cover picture only from a public web address, so the app adds your cover as the last
  tenth of a second of the reel and tells Instagram to use that moment.

  Your Instagram has to be a creator or business account. Set it up once in "API settings":
  1. In https://developers.facebook.com/apps/ create an app with the use case "Manage messaging & content on Instagram".
  2. In that use case open "API setup with Facebook login" and press "Add all required permissions".
  3. Paste the app ID and secret ("App settings", "Basic") into the app, press "Connect Instagram", and choose your Page and Instagram account.

  The app takes the account that is linked to your Page. If none is, it takes the one you ticked, or one in your business portfolio. You can also
  paste a token made at Meta under "API setup with Unified login", which needs no Page.

Instagram sometimes gives up on a video after all of it has arrived ("ProcessingFailedError"). The app then sends it again by itself, a few times.
Nothing is published before Instagram says that the video is ready, so it can't be posted twice.

**Several series.** Each series posts to its own YouTube channel and Instagram account. "API settings" shows those of the series you have open, and
the keys are entered only once. Make the second channel with the same Google account, because Google's sign-in for personal use lets nobody else in.
Link the second Instagram account to a Facebook Page of its own. With the same Facebook account, tick both Pages and both Instagram accounts when you
connect, because Facebook cuts off what you leave out. Another Facebook account needs a role in your Meta app first ("App roles"). The app refuses an account that belongs to another series.

**Lettering.** At the top of "Subtitles and post" you choose the letters for the covers, subtitles and end screens of a series. Covers and end screens
change at once, subtitles when you press "Update the subtitles". A text with signs that the old letters don't have, such as Cyrillic ones, is
written in modern letters.

The fonts are Montserrat, Pirata One, Grenze Gotisch, UnifrakturCook, Almendra, New Rocker and Germania One, all under the SIL Open Font License (OFL.txt).

Everything you make, and your keys, stay in the `data` folder. Do not share that folder.
