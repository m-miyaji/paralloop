# paralloop

[日本語](README.ja.md)

A player that loops videos from USB drives in sync across multiple Raspberry Pis.
Write the image to a microSD card, plug in a USB drive, and power on.

- Supported models: Raspberry Pi 3 Model B+ and Raspberry Pi 5 (1GB or more). You can mix them.
- All players on the same network (a plain Ethernet switch is enough) play in sync with the conductor.
- The role (conductor or ensemble) is set by which USB port the drive is plugged into.
- Nothing is written to the SD card, so you can cut the power at any time.

Version: v0.2.1

## Download

| Model | Image | microSD |
|---|---|---|
| Raspberry Pi 3 Model B+ | [paralloop-v0.2.1-pi3.img.xz](https://github.com/m-miyaji/paralloop/releases/download/v0.2.1/paralloop-v0.2.1-pi3.img.xz) (298 MB) | 4GB or larger |
| Raspberry Pi 5 | [paralloop-v0.2.1-pi5.img.xz](https://github.com/m-miyaji/paralloop/releases/download/v0.2.1/paralloop-v0.2.1-pi5.img.xz) (736 MB) | 8GB or larger |

Checksums: [SHA256SUMS](https://github.com/m-miyaji/paralloop/releases/download/v0.2.1/SHA256SUMS). Source code of the GPL software and older versions: [Releases](https://github.com/m-miyaji/paralloop/releases).

## How to use

1. Download the image for your model (see "Download") and write it to a microSD card.
2. Put the video in the top folder of a USB drive (FAT32 or exFAT). See "Video requirements".
3. Plug the USB drive into the **upper port** for the conductor, or the **lower port** for an ensemble player. See "Conductor and ensemble".
4. Connect all players to the same switch (or router) with Ethernet cables. No router or internet is needed: a plain switch, or a direct cable between two players, also works. Connect the HDMI displays (monitors or projectors) and **turn them on first**, then power on the Raspberry Pis.

The conductor waits about 15 seconds after booting, then starts playback. Ensemble players that boot within that time start together from the beginning. Players that boot later join in mid-playback.

Use the same image version on all players.

## Video requirements

| | Raspberry Pi 3 Model B+ | Raspberry Pi 5 |
|---|---|---|
| Codec | H.264 | H.265 (HEVC) |
| Size | up to 1920x1080 | up to 3840x2160 |
| Frame rate | up to 60 fps | up to 60 fps |
| Tested bitrate | up to 20 Mbps | up to 60 Mbps |
| File types | .mp4 .mov (tested); .mkv .m4v are accepted but not tested | same |
| Audio | AAC or MP3 (tested); no audio is fine | same |

- Pi 5 does not play H.264, and the 3B+ does not play H.265. When you mix models, export the video separately for each model.
- Make all videos the same length. If the lengths differ, ensemble players follow the conductor's length: a shorter video waits on its last frame, and a longer video is cut off.
- Portrait videos are not played. Rotate the video 90°, export it as landscape, and turn the display to portrait.
- Export with a constant frame rate (CFR). Variable frame rate videos (common with phone footage) have not been tested.
- If the drive has more than one video, the first one in name order is played. Files whose names start with a dot are ignored.
- Use AAC or MP3 audio. With ALAC (Apple Lossless) the Pi 5 picture lags about 150 ms (9–10 frames at 60 fps) behind the other players. Other audio formats have not been tested.
- Videos without audio also play. The volume is fixed.

## Conductor and ensemble

| Model | Conductor (only one) | Ensemble |
|---|---|---|
| Raspberry Pi 3 Model B+ | upper port next to the Ethernet port | lower port next to the Ethernet port |
| Raspberry Pi 5 | upper blue port | lower blue port |

- Other ports (the two outer ports on the 3B+, the black ports on Pi 5) and USB hubs are not supported.
- When you mix the 3B+ and Pi 5, use a Pi 5 as the conductor. With a 3B+ conductor, Pi 5 players appear to pause for about 1 second at each loop point.

## Display output

- 3B+: 1920x1080 at 60 Hz. If the display does not accept it, the largest mode up to 1920x1200.
- Pi 5: if the video is 3840x2160 and the display accepts 2160p, 2160p at the highest refresh rate the display offers. Otherwise 2160p60, then 1080p60, then the largest mode up to 3840x2160.
- At startup, the version, model, role, output, and video format are shown for 4 seconds.

## On-screen messages

| Message | Meaning and what to do |
|---|---|
| `No USB drive found.` | No USB drive is plugged in. Playback starts when you plug one in. |
| `No playable video file found on the USB drive.` | No video with a supported file type in the top folder. |
| `This video cannot be played.` | The video does not meet the requirements. The format found and what this model can play are shown. |
| `Multiple USB drives found.` | More than one USB drive is plugged in. Use one and restart. |
| `Unknown USB port.` | The drive is in an unsupported port or a USB hub. Use the correct port and restart. |
| `USB drive removed.` | The drive was removed (or became unreadable) during playback. Plug it in again and restart. |
| `Conductor not found. Waiting...` | An ensemble player cannot see the conductor. Check the Ethernet cables and the conductor's power. It resyncs automatically when the conductor returns. |
| `Multiple conductors found.` | More than one conductor. Use only one and restart. |
| `Version mismatch.` | Players with different versions are mixed. Use the same version on all players. |
| `Unsupported model: ...` | A model other than the 3B+ or Pi 5. |

## Known issues

- Loop point: the 3B+ pauses for about 0.2 seconds and the audio drops out. Pi 5 skips the last frame and may make a short click.
- With a Pi 5 conductor and 3B+ ensemble players, the 3B+ appears to freeze for the last ~0.2 seconds of each loop.
- Right after a loop point or after joining, players can be 1–3 frames apart for a few seconds. With frame rates other than 60 fps, about 1 frame of offset may be visible.
- When a 4K Pi 5 ensemble plays a video of a different length from the conductor's, it can be up to 3 frames off right after returning to the start, and recovers in about 10 seconds.
- Output is 60 Hz (30 Hz on displays that accept 2160p only up to 30 Hz), so 24, 25, and 50 fps videos may look slightly uneven in motion. This is not a sync error.
- Output is 16:9. On 16:10 or 4:3 displays, or with 16:10 or 4:3 videos, black bars appear. 16:9 videos are recommended.
- On Pi 5, there is a short black gap at the start of the first loop after power-on.
- A 3B+ ensemble player may briefly lose the picture right after playback starts.
- If an ensemble player's network connection drops, it pauses for a few seconds, shows `Conductor not found.`, and resyncs when reconnected.
- Connect and turn on the display before powering on the Raspberry Pi. If no display is connected at boot, the 3B+ plays at a fallback resolution. Connecting or reconnecting a display during playback is not supported; power the player off and on again.
- The Raspberry Pi 3 Model A+ has not been tested.

## Maintenance (SSH)

SSH is disabled. Put an empty file named `ssh` on the boot partition of the microSD card (`boot` on the 3B+, `bootfs` on Pi 5) to enable SSH while that card is running. Delete the file to disable it again.

- User: `pi`
- Password: `provided_by_miyaji`

This password is public. While SSH is enabled, do not connect the player to a network that others can reach, and delete the `ssh` file when you are done.

## Roadmap

- Remove the gap at the loop point (considering a custom player)
- Match the output resolution and aspect ratio to the display and video (16:10, 4:3, etc.)
- Match the output frame rate to the video
- Composite video output (3B+) and dual-display output on Pi 5

## Reporting problems

Please open an [issue](https://github.com/m-miyaji/paralloop/issues). Include the model, image version, video format (codec, size, frame rate), what happened, and a photo of the 4-second startup screen or the message.

## Source code

- `player/`: the player (Python 3, standard library only). In the images it is in `/opt/paralloop`.
- `system/`: scripts that make the images (for advanced users).
- The source code of the other software in the images (GPL and others) is in the [Releases](https://github.com/m-miyaji/paralloop/releases).

## License

paralloop itself is licensed under the MIT License (`LICENSE`).

The images include Raspberry Pi OS (3B+: based on Buster armhf 2022-01-28; Pi 5: based on trixie arm64 2026-10-06), omxplayer (3B+), mpv and FFmpeg (Pi 5), and other software, each under its own license. Source code for GPL and other copyleft software is provided in the same release as the images: `paralloop-v0.2.1-pi3-sources.tar` (3B+) and `paralloop-v0.2.1-pi5-sources.tar` (Pi 5). Checksums are in `SHA256SUMS`.

## Acknowledgements

The ideas behind these projects were a reference (no code was used): videolooper.de, LUPA, omxplayer-sync.
