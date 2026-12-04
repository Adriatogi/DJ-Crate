# Changelog

Each `## X.Y.Z` section becomes the notes of that GitHub Release.

## 1.1.0

- **Artists tab:** every artist on your songs (features count), their songs, crates and scenes. Each artist's picture is the cover of one of their songs (no extra Spotify requests). **No Artist** in the sidebar helps link songs you added yourself. Rename and Merge change DJ Crate only.
- **Scenes:** group artists (Bay Area, Houston…); open a scene to see all its songs, or send it to Rekordbox as a playlist.
- **Export library as folders:** the whole library copied into Crates/, Artists/ and Scenes/ folders.
- **AIFF and WAV:** import, play and tag lossless files (bought music, your own edits). Every song shows its quality (MP3 192, MP3 320, AIFF, WAV); click a lossless one to convert it (WAV → AIFF without loss, or → MP3 320), keeping the original if you like.
- **Export as folder:** copy a crate's or folder's songs into a normal folder, for Logic Pro or a friend.
- **Edits folder:** bounce edits and remixes from Logic (or anywhere) into your library's Edits folder; DJ Crate lists them for review and adds them as songs, with a **Made by** credit (the Remixer tag). Bouncing again with the same name updates the song.
- **SoundCloud:** with cookies on, SoundCloud Go+ users download from its better-quality source.
- Library updates now only lock out older versions of DJ Crate for real breaking changes. The new parts here are additions, so DJ Crate 1.0 can still open a library used by 1.1 (it just doesn't show the new things).

## 1.0.0

The first public release.

- **Download and run:** DJ Crate is now a self-contained app for Apple Silicon Macs. Python, ffmpeg and deno are inside it, so nothing else needs installing.
- **Update alerts:** DJ Crate checks GitHub once a day and tells you when a new version is out (Settings → About, where you can also turn it off).
- **Getting started guide** for first launch: library, Spotify, first playlist, links, downloads.
- **Cookies from Chrome** (and other browsers) work reliably: the cookies are read once instead of on every download, and Settings can test them.
- Open source under the GPL-3.0.
- yt-dlp 2026.10.26.
