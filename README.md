# SoundClock

SoundClock is a lightweight NVDA add-on that announces the current time using natural human voice recordings instead of text-to-speech. It works quietly in the background and tells you the time automatically, or whenever you ask for it.

- **Author:** [Suleman Anwar](https://github.com/sulemananwar268)
- **Download:** [Latest release](https://github.com/sulemananwar268/SoundClock/releases/latest)
- **Compatibility:** NVDA 2021.1 and later, last tested with 2026.3.3
- **License:** [GNU GPL v3](LICENSE)

## Features

- **Natural human voices:** Hear the time in recorded human speech, with two voices to choose from: Arslan Anwar and Lisa. If the chosen voice is missing, another one is used instead of staying silent.
- **Automatic announcements:** Hear the time every 5, 15 or 30 minutes, or every hour.
- **On-demand announcements:** Press a shortcut to hear the time at any moment. Pressing it again stops the current announcement and starts a new one.
- **Chimes:** Play one of two chimes before the time. You can use the voice and the chime together, or only one of them.
- **12-hour and 24-hour formats:** Choose how the time is announced.
- **Audio output device:** Choose which device plays the announcements. If that device is unavailable, SoundClock uses the system default.
- **Automatic updates:** Checks GitHub for a new version shortly after NVDA starts, and can download and install it for you.

## Installation

1. Download the `.nvda-addon` file from the [latest release](https://github.com/sulemananwar268/SoundClock/releases/latest).
2. Open the file and confirm that you want to install the add-on.
3. Restart NVDA when asked.

Automatic announcements are off at first. To turn them on, choose an interval in the settings.

## Settings

Press NVDA+Alt+T, or go to NVDA Menu > Preferences > Settings > Sound Clock. You can change:

- **Automatic announcement interval:** Off, 5 minutes, 15 minutes, 30 minutes or 1 hour
- **Time format:** 12-hour or 24-hour
- **Voice** and **Chime:** Which recordings to use
- **Audio Output Device:** Where announcements are played
- **Play Voice** and **Play Chime:** Turn each one on or off
- **Automatically check for updates when NVDA starts:** Turn automatic checks on or off
- **Check for updates now:** Check for a new version straight away

## Keyboard shortcuts

| Shortcut | Action |
| --- | --- |
| NVDA+Alt+F12 | Announce the current time |
| NVDA+Alt+T | Open the SoundClock settings |

You can change these in NVDA Menu > Preferences > Input gestures, under Sound Clock. You can also assign a shortcut there to check for updates.

## What's new

See the [releases page](https://github.com/sulemananwar268/SoundClock/releases) for downloads of every version.

- **2.2:** Time announcements play faster, with less silence between the words. Pressing the shortcut again restarts the announcement. The Bixbi voice is now called Lisa. Update checks keep working when GitHub's hourly limit is reached.
- **2.1:** Added automatic updates.
- **2.0:** Added a choice of audio output device, and compatibility with NVDA 2026.3.
- **1.1:** Fixed compatibility with NVDA 2026.1.
- **1.0:** Initial release.

## Credits

Created by [Suleman Anwar](https://github.com/sulemananwar268).

For feedback and suggestions, [contact us](mailto:suleman@arslananwar.com).
