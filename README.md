<p align="center">
  <img src="docs/assets/auto-seek.svg" alt="" width="96">
</p>
<h1 align="center">Auto Seek</h1>
<p align="center"><strong>Stop scrubbing. Skip to the part you want.</strong></p>

Auto Seek is a [Stash](https://github.com/stashapp/stash) plugin that reads each scene
with a small image model on your Stash server and does three things with what it sees:

- **Finds where the action starts** and takes you there: tap **Skip intro** on the
  player, or let it skip on its own. You choose what counts as the start, from kissing
  to sex positions, and when it picks the wrong spot, a flag on the player fixes that
  scene for good.
- **Maps every act across the scene** on a timeline under the player: one lane per
  act, a tap to jump to any of them, and zoom down to single frames.
- **Marks the acts for you** as Stash markers and scene tags, scene by scene after
  you've checked them, or across many scenes at once. It tags what else it sees as
  well: where the scene is set, what's worn and POV, and it shows where in the scene
  each item is seen.

It works in a few seconds when you open a scene, or ahead of time in the background if
you like, and no frames leave your server.

[See it in action](https://mrx-31415.github.io/stash-auto-seek/) ·
[Guide](https://mrx-31415.github.io/stash-auto-seek/guide/) · [Install](#install)

<p align="center">
  <img src="docs/assets/auto-seek-timeline.gif" alt="The Acts panel under Stash's player: hovering a lane shows that moment's frame, tapping an act's name steps through its stretches, Ctrl + scroll zooms in to per-frame bars, a ruler and a row of frames, and Fit shows the whole scene again" width="760">
</p>
<p align="center"><sub>The act timeline on a real 43-minute scene, pixelated: the lanes and scores are what the model saw in it.</sub></p>

<p align="center">
  <img src="docs/assets/auto-seek-demo.gif" alt="Stash's player with Auto Seek: while the intro plays, the strip under the player fills with the frames the server scored, the start is found, and Skip intro jumps there" width="480">
</p>
<p align="center"><sub>Finding the start and skipping there. Demo footage from <a href="https://peach.blender.org">Big Buck Bunny</a> (CC BY 3.0, © Blender Foundation).</sub></p>

## Install

Add this plugin source under **Settings > Plugins > Available Plugins**, then install
**Auto Seek** and reload plugins:

```text
https://mrx-31415.github.io/stash-plugins/main/index.yml
```

Auto Seek needs Stash v0.31 and the `python` Stash already uses for plugins. Installs
from the Stash Curator source
(`https://mrx-31415.github.io/stash-curator/index.yml`) keep receiving updates there.

**Moving from the Stash Curator source:** uninstall Auto Seek there and install it from
the source above, in either order. Uninstalling leaves Auto Seek's data folder behind,
and the new install picks up its start points and your marks the first time it runs.
Don't delete the old plugin folder by hand before that.

Development builds from `main`: `https://mrx-31415.github.io/stash-auto-seek/dev/index.yml`.

## Development

Auto Seek was developed in [stash-curator](https://github.com/mrx-31415/stash-curator)
until 0.2.0; references like `mrx-31415/stash-curator#473` in the history point there.

```bash
python -m pytest tests --ignore=tests/integration   # unit tests; needs pytest and node
python scripts/build.py         # dist/auto-seek.zip and dist/auto-seek-index.yml
python scripts/build.py --dev   # the dev source in dist/dev/
```

The integration tests run the built plugin in a throwaway Stash (Docker), with one
synthetic clip scanned, and drive Stash's own scene page with Playwright:

```bash
pip install -r tests/integration/requirements.txt && playwright install chromium
scripts/integration                      # everything, against stashapp/stash:v0.31.1
scripts/integration -m "not model"       # skip the tests that download and run the model
STASH_IMAGE=stashapp/stash:latest AUTO_SEEK_FILES=~/.cache/auto-seek-files scripts/integration
```

`AUTO_SEEK_FILES` keeps the downloaded model and runtime (about 100 MB) between runs;
`KEEP_STASH=1` leaves the Stash running afterwards. CI runs them against v0.31.1 and
`latest`.

Commits follow [Conventional Commits](https://www.conventionalcommits.org/):
release-please bumps `version:` in `auto-seek/auto-seek.yml`, updates
`auto-seek/CHANGELOG.md` and tags `auto-seek-vX.Y.Z`; the release workflow then
attaches `auto-seek.zip` and `auto-seek-index.yml`, which the plugin hub mirrors.

`scripts/build_auto_seek_runtime.sh` builds the musl ONNX Runtime bundles served from
the `auto-seek-runtime-v1` release of stash-curator.

### The development plugin

`auto-seek-dev/` is a second plugin, **Auto Seek Dev**, with tools for improving the
model: a review mode on the act timeline (mark an act as there or not at the frame on
screen; the marks go into Auto Seek's cache as training labels) and a review queue (new
scenes and the spots in them where two models disagree, built offline into
`auto-seek-dev/data/review_queue.json`; `n` jumps to the next spot, `y` / `x` mark it).
It is never packaged (`scripts/build.py` takes `auto-seek/` only) and hooks into the
timeline through `window.AutoSeekExtensions` (see "extensions" in `auto-seek.js`). To
use it, copy the folder next to an installed Auto Seek, so that the two folders are
siblings in Stash's plugins folder, and reload plugins. The integration tests install
it the same way.

### Auto Cover

`auto-cover/` is a second plugin, **Auto Cover**, in progress and not yet in the
plugin sources: it picks the best frames of a scene for its cover, on the server.
**Suggest covers** on the scene page scans the scene live and offers the five best
frames; the cover is made from the sharpest frame of the same moment within 1.5 s,
graded (skin-aware white balance, levels and tone curve, a little sharpening) and
set with the old cover backed up for **Restore**. Two tasks cover a library:
**Generate missing covers** (scenes without one) and **Replace default covers**
(also scenes whose cover is the one Stash made itself, the frame at 20 % of the
scene; scraped or hand-picked covers are left alone). **Improve previews** makes each
scene's preview video from its best moments (clips spread out, clear of cuts,
favouring a visible face), in Stash's own format, in place of Stash's or where
Stash has made none; a setting does the same for new scenes, so previews can
be left out of Stash's own Generate. Like Auto Seek it downloads
its models (image, person and grade, about 250 MB) and ONNX Runtime on first use.

```bash
python scripts/build.py --plugin auto-cover   # dist/auto-cover.zip and dist/auto-cover-index.yml
```

### The site

`docs/` is the site at https://mrx-31415.github.io/stash-auto-seek/ (Jekyll, built by
the Pages workflow together with the dev source in `dev/`). It moved here from
stash-curator; the old Auto Seek pages there redirect to it.

## License

[AGPL-3.0](LICENSE)
