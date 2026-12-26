---
title: Auto Seek for Alcova
description: Install and use Auto Seek in Alcova, where it goes through a scene and shows what happens when.
permalink: /alcova/
icon: auto-seek.svg
---

# Auto Seek for Alcova

Auto Seek also works in [Alcova](https://github.com/mrx-31415/alcova). It goes through a
scene's video and shows what happens when, with the same models as the
[Stash plugin]({{ '/guide/' | relative_url }}). Nothing it finds becomes part of your
library until you say so, unless you choose otherwise.

## Install

It needs an Alcova newer than 0.2.0, and either Python 3.12 on the server or a
[worker machine](https://github.com/mrx-31415/alcova/blob/main/docs/v1/workers.md).

1. On the server, make the file `plugins.toml` in Alcova's data folder, or add the
   address to the list if the file is there already:

   ```toml
   sources = ["https://github.com/mrx-31415/stash-auto-seek/releases/latest/download/auto-seek-alcova.toml"]
   ```

2. In Alcova, open **Settings → Plugins** and select **Check for updates**. Install
   **Auto Seek**.
3. Read what it asks for, and select **Allow and turn on**.

The first scene takes longer, as the model is fetched then: about 120 MB for Fast,
150 MB for Accurate and 0.5 GB for Large. Each file is checked against a pinned checksum.
A graphics card uses files of its own.

A plugin is a program with the server's own rights. Name only sources you trust.

**How closely it looks** is a setting: one frame every 10, 5, 2 or 1 seconds. Closer follows what
happens more exactly, and takes longer. On a graphics card one a second took two to three times as
long as one every ten in our tests, about a minute for a 36-minute video in 1080p. Without one it
can take many times as long. Something still has to last a while to become a moment.

**Where it runs** is under its settings. On a worker machine it sets up what it needs by
itself, and uses an NVIDIA graphics card of the GTX 16 or RTX 20 series or newer (about
2.4 GB more to fetch). The video is copied there for the scan and deleted afterwards.

## One scene

Open a scene, go to the **Auto Seek** tab below the video and select **Run Auto Seek**.
The timeline fills in while it looks.

- **The line below the video** shows what there is most of at each time. Drag along it to
  see the frame, and let go to play from there.
- **All lanes** shows each thing in a lane of its own.
- **Also seen** has clothes and the like. Where a lane is empty it may still be there:
  Auto Seek only marks what it is sure of.
- **Moments to look at** wait for your answer. Those with a tick are added. The pen corrects
  one first, and the cross means it isn't proposed again. What it isn't sure of has no tick.
- **Tags** for the whole scene wait in the same place.

What you add can be undone, right away or later under **Changes**.

## Skip intro

**Skip intro** is in the player, and the key <kbd>s</kbd>, until shortly before the action
starts. **Intro…** in the Auto Seek tab lets you choose what counts as the start, have the
intro skipped by itself, or say where it ends in this one scene.

## Many scenes

- Choose scenes with **Select** on the Scenes page and select **Run Auto Seek**, or do it from
  a studio or a collection. Scenes it has been through already are left out unless you
  want them again.
- **Auto Seek results**, under More, lists every scene it went through, with its timeline,
  what was added and what waits. From there you can go through them one after the other.
- Under **Settings → Plugins** you can have it run on new scenes by itself, and choose
  whether what it finds waits for you or is added.

## When something goes wrong

| What you see | What to do |
|---|---|
| No Auto Seek tab | It is off, or the video's length isn't known yet. An administrator turns it on under Settings → Plugins |
| It waits | The tab says for what: other scenes, a machine that is asleep, or work that is paused |
| Its machine isn't chosen | Settings → Plugins → Auto Seek → Where it runs |
| A new version is worse | **Go back** on the same page |
| What it finds has no tag | Select **Choose a tag** on it, or set them all under Settings → Plugins |

**Uninstall** is on the same page. Moments and tags you added stay.
