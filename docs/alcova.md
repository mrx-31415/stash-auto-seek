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

1. In Alcova, open **Settings → Plugins**. Auto Seek is under **More plugins**: select
   **Install**. If it isn't there yet, select **Check for updates**.
2. Read what it asks for, and select **Allow and turn on**.
3. To use a worker machine, pick it under **Where it runs**.
4. Select **Try the speed** to see [what suits your hardware](#what-suits-your-hardware).

The first scene takes longer, as the model is fetched then: about 120 MB for Fast,
150 MB for Accurate and 0.5 GB for Large. Each file is checked against a pinned checksum.
A graphics card uses files of its own.

A plugin is a program with the server's own rights. Install only those you trust.

**How closely it looks** is a setting: one frame every 10, 5, 2 or 1 seconds. Closer follows what
happens more exactly, and takes longer. On a graphics card one a second took two to three times as
long as one every ten in our tests, about a minute for a 36-minute video in 1080p. Without one it
can take many times as long. Something still has to last a while to become a moment.

**Where it runs** is under its settings. On a worker machine it sets up what it needs by
itself, and uses an NVIDIA graphics card of the GTX 16 or RTX 20 series or newer on Linux and Windows
(about 2.4 GB more to fetch). Windows and Mac workers are in beta, and need an Alcova newer than 0.3.0. The video is copied there for the scan and deleted afterwards.

## What suits your hardware

How long a scene takes depends on the computer far more than on anything else. **Try the speed**, in
the plugin's settings, measures it: with one of your videos it goes through each model and
each distance between frames for up to 20 seconds, on the computer Auto Seek runs on. It then says how long
an hour of video takes, and suggests the largest model that needs less than two minutes for it,
looking as closely as it can within that time. **Use this** takes the suggestion. The table below it
has all the times: select one to use that choice instead.

All three models are fetched for it, 0.7 GB, or 1.7 GB with a graphics card. On a slow computer it stops before the larger ones.
The next scan deletes those that aren't used. Other programs that use the graphics card at the same time make it look slower than it is.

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
