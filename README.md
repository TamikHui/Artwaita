<p align="center">
  <img src="data/icons/hicolor/512x512/apps/io.github.tamikhui.Artwaita.png" width="112" alt="Artwaita application icon">
</p>

<h1 align="center">Artwaita</h1>

<p align="center">
  <strong>Explore the Art Institute of Chicago collection — even offline.</strong>
</p>

<p align="center">
  <a href="https://flatpark.org/apps/io.github.tamikhui.Artwaita/"><img src="https://img.shields.io/badge/Get%20it%20on-FlatPark-4a86cf?style=for-the-badge&logo=flatpak&logoColor=white" alt="Get it on FlatPark"></a>
</p>

<p align="center">
  <a href="https://github.com/TamikHui/Artwaita/actions/workflows/tests.yml"><img src="https://github.com/TamikHui/Artwaita/actions/workflows/tests.yml/badge.svg" alt="Tests"></a>
</p>

<p align="center">
  <a href="README.md">English</a> ·
  <a href="README.ru.md">Русский</a> ·
  <a href="README.pt-BR.md">Português (Brasil)</a>
</p>


A native GNOME gallery of the whole collection of the Art Institute of Chicago (over 100,000 works with images).
Built with GTK 4, libadwaita and Python (PyGObject), packaged as a Flatpak.

- The collection is downloaded from the museum's API in the background and stored on your device
  (`~/.local/share/artwaita/catalog.sqlite3`), so you can browse, search and filter it offline
- Search by title, artist, style, origin or year (accent-insensitive)
- Filter by art style; optionally show public-domain works only (Preferences)
- Search by description (optional, off until you turn it on): finds works by what they show, in English or Russian, after a
  one-time download of the model (346 MB). It needs extra Python packages, which the Flatpak and the release archives
  include; see [Search by description](#search-by-description)
- Available in English, Brazilian Portuguese (Português (Brasil)) and Russian (Русский); the default follows the system language, falling back to English
- Grid cards show every painting whole, never cropped: a fixed `240×200` area with an `8 px` mat keeps the rows even
- Favorites stored locally in `~/.local/share/artwaita/favorites.json`; their images are saved for offline use and never removed from the cache
- View a painting full screen: just the bare picture, no bars or buttons (button in the header, click on the picture or `F11`; click again, `Esc` or `F11` to leave; the cursor hides itself after 1 second when opened, after 2 seconds of stillness later and at once on a key press; shakes under 5 px do not bring it back)
- Zoom in on details in the full-screen view: pinch with two fingers, press `+` / `-`, or hold `Ctrl` and turn the mouse wheel (up to 6×). Move the enlarged picture with a finger, by dragging with the mouse, or with the wheel. `0` or a tap brings it back to fit the window; one more tap leaves
- Save high-resolution images of public-domain works
- Adaptive layout (desktop and phone, from 360 px wide), follows the system light/dark style. On a narrow window the view switcher moves to the bottom, and the buttons on a work's page stack one under the other
- Image cache in `~/.cache/artwaita`, with a size limit you can set (Preferences)

## How the collection is loaded

- The app ships with 36 works (`data/artworks.json`), so the very first start works without a connection.
- On the first start the app downloads **one file**, a snapshot of the catalog (about 12 MB, one request), and
  reads it into its database in a few seconds while the grid fills up. The snapshot is made from the museum's own
  nightly data dumps (see below); the museum asks everyone who wants all of its data to use those, not the API.
- After the snapshot, the museum's API (`https://api.artic.edu/api/v1/artworks`, only the fields the app shows) is
  asked only what changed since the snapshot was made: a few pages, newest changes first, stopping when three
  pages in a row hold nothing new. The app keeps the works that have an image.
- Without a snapshot the app does **not** read the whole collection through the API (some 1,300 requests), which the
  museum asks not to do. It shows the works it has, says that the collection can’t be downloaded yet, and looks for
  the snapshot again in an hour and at the next start. So the snapshot has to be published before a release. Only
  `ARTWAITA_SNAPSHOT_URL=""`, for development, makes it read the API page by page, one request per second.
- **A metered connection** (a mobile hotspot, a data plan: what the system's `GNetworkMonitor` reports) holds the big
  download back: the status line says “Paused on a metered
  connection” and the pass goes on by itself when the connection is not metered any more, or as soon as the switch
  *Download on metered connections* in the preferences is turned on (it is off by default). *Refresh Collection* in the
  menu downloads anyway, once. Switching to a metered connection in the middle of a download stops it at the next page,
  and it continues from there. The quick checks (a few requests) are never held back, and neither are the pictures
  you open.
- **The pictures of the favorites** are held back the same way: a public-domain favorite is saved for offline use in
  sizes up to 3,200 pixels wide (megabytes per work), so while the connection is metered and the switch is off,
  starring a work saves nothing more (the card and the detail picture you have seen are on disk anyway), and
  everything that waited is saved when the connection is not metered any more or the switch is turned on
  (`src/artwaita/offline.py`).
- Later starts only check what changed recently (a few requests), at most every two weeks;
  **Refresh Collection** in the main menu does it at once.
- Works the museum has withdrawn are found by a full pass, every 180 days (`FULL_PASS_AFTER_S` in `sync.py`),
  because the quick checks cannot see a withdrawal. It starts from a fresh snapshot: every work in it is noted,
  and for each local work that was not met the museum is asked by id (100 at a time). A work is removed only if
  the museum leaves it out of two answers in a row (an answer may be cut short), and never on an answer that
  lacks all of many works; favorites are never removed. If no snapshot can be
  had, a catalog that already works is not worth a thousand requests: the pass is put off to the next time.
- **Refresh Collection** never restarts an unfinished first download; it continues where it stopped.
- Without a connection the app says so and shows what is saved; it keeps trying and continues when the network returns.
- The grid is virtual (`Gtk.GridView` on a model that reads the database in blocks), so the size of the collection
  does not matter for speed or memory. Pictures are requested only for cards that can be seen.
- Only images of public-domain works are offered in large sizes and for saving, as the museum asks;
  `public_domain_only` hides everything else. The other works are shown in a lower resolution (`843` px wide), and
  their detail page says so.
- Of the AIC only the sizes it recommends are asked for: `843` px, and `1686` px for public-domain pictures
  (the full-screen viewer, a detail page on a scaled screen, offline favorites and **Save Image…**). Never wider, and
  not the original. A large picture gets `LARGE_TIMEOUT` seconds and one more try after a timeout.
- Favorites are saved for offline use. This is gentle on the museum: one request at a time with a pause of
  `PREFETCH_PAUSE` seconds, each picture once, and a size the museum has refused (`400`, `403`, `404`) is not asked
  for again for 30 days. A favorite's files are never removed to make room.
- Where the API is used it takes only the fields it needs and keeps to the one-request-per-second rule.

## The catalog snapshot

The museum publishes a dump of its data every night
(<https://artic-api-data.s3.amazonaws.com/artic-api-data.tar.bz2>, described in
<https://github.com/art-institute-of-chicago/api-data>). `tools/build_snapshot.py` turns it into two files:
`manifest.json` and a data file named after its content (`catalog-<hash>.jsonl.gz`, gzip-compressed JSON Lines,
one work per line, in the order of the API's own list). `.github/workflows/snapshot.yml` runs it every Monday
and publishes the files as assets of the release tagged `catalog-snapshot`; the app reads
`data.SNAPSHOT_URL`, which must name the repository that hosts it (a wrong address only means the fallback
above is used). To build one by hand:

```sh
curl -O https://artic-api-data.s3.amazonaws.com/artic-api-data.tar.bz2
python3 tools/build_snapshot.py artic-api-data.tar.bz2 out/     # about 10 s; refuses a dump with under 50,000 works
```

Publishing replaces the manifest while apps may be reading it: one that has read the old manifest is on its way
to the old data file. So the workflow never deletes a data file straight away. `tools/prune_snapshot_assets.py`
keeps the file that the new manifest names, the one that the replaced manifest named (it goes with the next run, a
week later) and anything younger than three days, and deletes nothing at all if the replaced manifest cannot be read.

One gap cannot be closed on the server: GitHub cannot replace an asset in one step, so `manifest.json` is missing for
a second or two while it is uploaded (Monday, 04:17 UTC). The app covers it: an answer of "not found" from the snapshot
host is tried once more, 10 seconds later (`SNAPSHOT_NOT_FOUND_RETRIES`; the try reads the manifest again, so it also
finds the new data file if the old one has been deleted in between), and the status line keeps saying that the
collection is downloading. Only when the host says so twice does the app use the museum's API: a snapshot that is
not published at all costs that one wait, and no error is shown. Other refusals (`400`, `401`, `403`, `410`) are final at once, and
so is a `404` from the API itself. Versions of the app from before this change give up at the first `404`.

A snapshot that cannot be read leaves every new user with only the works that ship with the app. So `tools/check_snapshot_url.py` reads the published snapshot back with the app's own code,
from the address built into the app, and checks that this address is the one the repository publishes to. It runs
at the end of the snapshot workflow, and in `.github/workflows/snapshot-url.yml` when `data.py` changes and once a week.
Run it by hand with `python3 tools/check_snapshot_url.py --repository owner/name`.

The app does not trust what it downloads (`src/artwaita/snapshot.py`): the manifest must be well formed and can
only name a file in its own folder; the download is capped in size and must match the SHA-256; every record is
validated field by field (a bad record is skipped, and an image id that could change a picture's address is
refused; the same rule applies to what the API returns, and the image cache refuses such an id too); and the works
that a snapshot lacks are never deleted on its word alone but only after the museum confirms it. Only `http` and `https` addresses are used. The data is the museum's (metadata released as CC0);
the pictures are still fetched from the museum's image server as before.

## Several museums (in progress)

`src/artwaita/sources.py` describes the museums: `id = (museum << 48) | the museum's own number`, with `aic=0`,
`cma=1`, `met=2`, `rijks=3` (the AIC's ids are unchanged), the address of a work's page and of its pictures.
A IIIF museum (AIC, Rijksmuseum) serves any width. Cleveland and the Met have two files per work, which are cached
under the widths 843 and 3200. `image_path` holds what their addresses need: `<accession>/<accession>` for
Cleveland, `<department>/<file>` for the Met. Image ids outside the AIC start with the museum's key.

Which museums are on is the setting `museums` (only the AIC at first). The preferences offer another museum only
once its snapshot is published (or its works are already on the device), so no new release is needed for that. Switching one off hides its works and stops
its download; the data and the favorites stay. The AIC is synchronised by `sync.py`; the others come from snapshots
alone (`museumsync.py`), which looks at each again after 14 days, downloads only if the manifest names new data,
and removes works the snapshot no longer has (never favorites, and nothing if more than half would go).
Nothing but the AIC's snapshot is published until the workflow has run for the others.

The builders are in `tools/sources/` and `.github/workflows/snapshot.yml` runs them:

* `aic.py` turns the museum's nightly dump into a snapshot (`tools/build_snapshot.py` is its old name);
* `cma.py` reads Cleveland's whole list of CC0 works from its API, a few dozen requests;
* `met.py` asks for every object, one request each, and `rijks.py` harvests OAI-PMH (EDM), 50 records each. Both
  stop after `--minutes`, keep where they are in a state file (an asset `state-<museum>.jsonl.gz` of the release)
  and go on in the next run. A snapshot is written only when the first pass is complete; later passes ask for what
  changed, at most every `--every` days.

No builder publishes a snapshot with less than 90 % of the works of the published one, or one that is too big for
the app. They were written from the museums' documentation and tested on made-up answers; **they have not been run
against the museums' servers**, so read the log of the first run of each.

Each museum has its own files in the `catalog-snapshot` release: `manifest.json` (AIC) and `manifest-cma.json`,
`manifest-met.json`, `manifest-rijks.json`. The AIC's stays in **format 1**, which released versions of the app
read; the others use format 2, which names the museum in the header.

## The catalog file and its version

The catalog (`src/artwaita/catalog.py`) is a SQLite file that knows its own version (`PRAGMA user_version`).
On start the app reads that number and, only if it is behind, brings the file up inside one transaction that
holds the write lock: a second copy of the app that starts at the same moment waits and then finds the work done,
and a step that fails is rolled back and leaves the file exactly as it was. A normal start only reads.

- **To change a table**, add a function to the end of `_MIGRATIONS` (it turns version N into N + 1) and bump
  `SCHEMA_VERSION`. A test fails until the two agree. Never edit a step that has been released.
- **A file written by a newer app** is refused (`SchemaTooNewError`) and left untouched, never set aside as damaged.
- **`search_text`** (the folded copy of title, artist and so on) needs no step of its own: the file keeps a
  fingerprint of what `fold()` and `Artwork.search_text` produce for a fixed sample, and when the code gives another
  one the column is made again from the other columns. About a second for 130,000 works, once.

## Search by description

Type what you want to see (*red flowers on a Japanese print*, *спокойное море и лодка*) and the works that fit come
first, in any language: the words of the query find some works, and a model of what the text means finds the others.
It is **off until the user turns it on**: a banner under the search field offers it (with the size of the download),
and the same switch is in the preferences, where the model can also be removed. Everything runs on this device and
works without the internet once it is set up; there is no server of ours in it.

- **The model** is the text part of EmbeddingGemma 2 (Apache-2.0, int8, community ONNX export), 346 MB: three files at a
  fixed revision on Hugging Face (`embedding.MODEL`), each checked against its size and SHA-256 before it is used,
  downloaded to `~/.local/share/artwaita/models/` with resume. It is loaded when a search needs it and let go of after
  two minutes.
- **Making the index.** After the download every work gets a vector of 256 numbers (int8, 260 bytes; about 34 MB for
  130,000 works) made from its title, the museum's description of the picture, artist, medium, style and origin. This is
  done in the background (the switch *Prepare faster* in the preferences drops the pauses and takes more processors),
  16 works at a time, on one worker thread with two threads of the ONNX Runtime and pauses as long
  as the work (`semantic.DUTY`; three times as long while the collection is downloading, `BUSY_SLOWDOWN`), and not while the
  system is saving power. It reads only text from the catalog: no picture is downloaded and no museum is asked for anything. The search
  works on whatever is done. The vectors live in the catalog file (table `embeddings`, schema version 2); a new or changed
  work gets its vector on its own, a withdrawn one loses it (a trigger), and vectors made by another model are thrown away.
- **Searching.** The query is asked of the model as it was trained (`task: search result | query: …`), the vectors are
  compared with the vectors of the works (`vectorindex.rank`), and the works that have every word of the query get a
  bonus, so that an exact word beats a hunch. The best matches replace what the words found as soon as they are ready.
  `SEMANTIC_TOP`, `HIT_LIMIT`, `KEYWORD_BONUS`, `RELEVANCE_CUT` and `MIN_BY_MEANING` are first guesses, not tuned.
- **Packages.** It needs `numpy`, `onnxruntime` and `tokenizers` (`requirements-semantic.txt`). A build without them
  does not offer the banner; the preferences still show the group, switched off, and say that the build lacks it. A Flatpak made from an official release archive has to carry them
  inside the archive, built for each architecture.
- **A metered connection.** The user's click on the banner is taken as consent (the size is on the button). A download
  that was started in an earlier session waits for a connection that is not metered, like the collection does.

**Before a release** run the two tools. The tests use a made-up model with the same inputs, outputs and file layout as
the real one, so they prove the code around it; the real weights have not been run in the development environment.

```bash
python3 tools/pin_model.py          # the sizes and checksums in embedding.py against the files on Hugging Face
python3 tools/semantic_check.py     # loads the real model: does it rank in English and Russian, how long per work
```

What is still unknown until `semantic_check.py` has been run on a real machine: the speed of the indexing (the tool
prints the time for the whole collection), how well the model finds paintings rather than short sentences, and whether
the graph has exactly the inputs and the output that its model card describes (if not, the code says so instead of
returning wrong results).

## Languages

Translations are plain Python modules in `src/artwaita/locales/` (no build step). To add a language,
copy `pt_BR.py`, translate it, and add the code and the language's own name to `LANGUAGES` in
`src/artwaita/i18n.py` (the installation picks the file up by itself). A test checks that nothing is missing or left over.
The titles, artists and descriptions of the works come from the museum in English.

### Names of styles, places and materials

These are not messages: there are thousands of them and the museum keeps adding more. They live in
`src/artwaita/glossaries/<code>.py`, one plain module of tables per language (see `glossary.py`), and are
translated only where a person reads them. The catalog, the style filter and the database keep the museum's English,
so nothing else depends on a language, and a search typed in a language that has a glossary finds what it names.

- A value is translated completely or not at all: whatever a glossary does not have is shown as the museum
  wrote it, so a glossary can start small. Each translated line keeps the museum's wording in its tooltip.
- To add a language, copy `glossaries/ru.py` and translate it. Nothing else needs to be told about it: the module
  is found by name (`pt_BR` falls back to `pt`) and `meson` installs the whole folder.
- `tools/glossary_coverage.py ru` lists what is still missing, the most common values first, so that the long tail
  can be worked through in the order that matters.
- Another museum that publishes in English needs nothing here. One that publishes in another language needs its own
  glossaries; keep them apart from these.

## Install in one step

Open a terminal, **drag `build.sh` into the terminal window** and press Enter.
The script builds the Flatpak and installs it for your user; then start it from the app grid
or with `flatpak run io.github.tamikhui.Artwaita`.

Other commands:

```bash
./build.sh run        # build, install and launch
./build.sh test       # tests only
./build.sh check      # tests, then build and install
./build.sh dev        # start from the source tree, no build (needs GTK 4 + libadwaita)
./build.sh meson      # plain Meson build into ./build/install
./build.sh clean      # remove build directories
```

Requirements: `flatpak` and `flatpak-builder` (on Fedora Silverblue: `rpm-ostree install flatpak-builder`,
or `flatpak install flathub org.flatpak.Builder` — the script uses either one).
If the GNOME 51 runtime and SDK are missing, they are downloaded from Flathub automatically.
If the build fails because of `rofiles-fuse`, the script retries without it.

## Run from the source tree

```bash
sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1   # Debian/Ubuntu, libadwaita >= 1.5 (1.6 adds the native spinner, 1.8 the keyboard shortcuts dialog; older ones are covered by fallbacks)
PYTHONPATH=src python3 -m artwaita
```

## Build and install with Meson

```bash
meson setup build --prefix="$PWD/build/install"
meson install -C build
build/install/bin/artwaita
meson test -C build
```

## Build the Flatpak by hand

```bash
flatpak install flathub org.gnome.Platform//51 org.gnome.Sdk//51
flatpak-builder --user --install --force-clean build-dir io.github.tamikhui.Artwaita.json
flatpak run io.github.tamikhui.Artwaita
```

You can also open `io.github.tamikhui.Artwaita.json` in GNOME Builder.

The manifest installs `numpy`, `onnxruntime` and `tokenizers` (`requirements-semantic.txt`) with `pip` while it
builds, so the build has search by description. That needs the network at build time, so it is for local builds; for a
Flathub build the packages must be listed as sources with checksums, for example with `flatpak-pip-generator`.

## Tests

```bash
python3 -m unittest tests.test_core                 # database and its versions, API mapping, languages, settings, favorites
python3 -m unittest tests.test_sync                 # the download, against a fake museum API
python3 -m unittest tests.test_snapshot             # the snapshot files, and the tools that build and publish them
python3 -m unittest tests.test_modelstore           # the download of the search model: resume, checksums, space
python3 -m unittest tests.test_semantic             # texts, the model (a made-up one), vectors, ranking
python3 -m unittest tests.test_semantic_service     # the service: states, indexing, search, errors
python3 -m unittest tests.test_builders             # the builders of the museums' snapshots, on made-up answers
xvfb-run -a python3 tests/test_ui.py                # real window under a virtual display
```

The tests use local servers and temporary folders, so they need no internet and never touch your own data.
The three on search by description need `numpy`, `onnxruntime` and `tokenizers` and skip what they cannot run without them.

## Releasing

1. Set the version in `meson.build` and add a `<release>` with that version and date to the metainfo file.
   Put `gallery.png`, `favorites.png` and `preferences.png` into `data/screenshots/`.
2. Push a tag `vX.Y.Z`. `.github/workflows/release.yml` builds `artwaita-X.Y.Z-linux-<arch>.tar.gz` for x86_64
   and aarch64 inside the GNOME 51 SDK (`packaging/build-release.sh`), checks that it imports on the GNOME 51
   runtime, and publishes a GitHub release.
3. The release also carries `flatpark-package.tar.gz`: the directory to add to
   [FlatPark](https://flatpark.org/docs/packagers/submitting/) under `registry/`, with checksums and sizes filled in.
   Its sources are in `packaging/flatpark/`. Build, install and use it before opening the pull request
   (`packaging/FLATPARK_PR.md` has the text to start from).

The archive is made for one place, `/app/extra/artwaita`; it is not a general Linux download. In the FlatPark pull
request add a row for the app to `docs` → *Upstream approvals* (required by `upstream_approved: true`).

## Data

Metadata (CC0) comes from the Art Institute of Chicago API; images are loaded on demand from its IIIF service
(`https://www.artic.edu/iiif/2`). Images of public-domain works are CC0; other images may be protected by copyright.
`ARTWAITA_API_BASE` points the app at another API server (for development).
