# Changelog

Each `## X.Y.Z` section becomes the notes of that GitHub Release.

## 1.0.0

The first public release.

**Getting DJ Crate**
- **Download and run:** a self-contained app for Apple Silicon Macs. Python, ffmpeg and deno are inside it, so nothing else needs installing.
- **Update alerts:** DJ Crate checks GitHub once a day and tells you when a new version is out (Settings → About, where you can also turn it off).
- **Getting started guide** on first launch: library, Spotify, first playlist, links, downloads, Rekordbox, and (optional) edits in Logic Pro.

**Artists and Scenes**
- **Artists tab:** every artist on your songs (features count), with all their songs, crates and scenes. Each artist's picture is the cover of one of their songs. **No Artist** helps link songs you added yourself. Rename and Merge change DJ Crate only.
- **Scenes:** group artists (Bay Area, Houston…) by dragging them onto a scene; open a scene to see all its songs.
- **Min. songs:** artists with fewer songs are tucked into a Hidden section, and (by default) left out of exports.

**Edits, remixes and Logic Pro**
- **Edit in Logic Pro** (or Ableton, FL Studio…) from any downloaded song's card.
- **Edits folder:** bounce edits and remixes into it; DJ Crate lists them for review and adds them as songs, with a **Made by** credit (the Remixer tag). Bouncing again with the same name updates the song.
- **AIFF and WAV:** import, play and tag lossless files. Every song shows its quality (MP3 192, MP3 320, AIFF, WAV); click a lossless one to convert it (WAV → AIFF without loss, or → MP3 320), keeping the original if you like.

**Rekordbox**
- Every crate, set, artist and scene is sent as a playlist (Settings → Rekordbox → Send…), with **Update now**. Import a whole folder at once in Rekordbox: right-click it → Import Playlist.

**Exporting**
- **Export as folder:** a crate's songs as a normal folder, for Logic Pro or a friend.
- **Export library as folders:** everything into Crates/, Artists/ and Scenes/ folders.

**Also**
- **Cookies from Chrome** (and other browsers) work reliably: read once instead of on every download, and Settings can test them. SoundCloud Go+ users download from its better-quality source.
- DJ Crate only talks to Spotify when you do something (log in, import, re-sync, search), so your Spotify app isn't rate-limited.
- Open source under the GPL-3.0.
- yt-dlp 2026.10.26.
