import array
import contextlib
import datetime
import os
import queue
import threading
import wave

import config
import globalPluginHandler
import gui
import nvwave
import scriptHandler
import wx
from logHandler import log
from utils import mmdevice

from . import updater

DEFAULT_OUTPUT_DEVICE = nvwave.WavePlayer.DEFAULT_DEVICE_KEY

confspec = {
    "interval": "integer(default=0)",
    "timeFormat": "string(default='12h')",
    "voice": "string(default='default')",
    "chime": "string(default='Chime.wav')",
    "playChime": "boolean(default=True)",
    "playVoice": "boolean(default=True)",
    "outputDevice": f"string(default={DEFAULT_OUTPUT_DEVICE!r})",
}
config.conf.spec["soundClock"] = confspec


def get_output_devices():
    devices = []
    try:
        for device in mmdevice.getOutputDevices(includeDefault=True):
            devices.append((device.friendlyName, device.id))
    except Exception:
        log.exception("SoundClock: Could not enumerate Windows audio output devices")

    if not any(device_id == DEFAULT_OUTPUT_DEVICE for _name, device_id in devices):
        devices.insert(0, ("System Default", DEFAULT_OUTPUT_DEVICE))
    else:
        devices = [
            ("System Default" if device_id == DEFAULT_OUTPUT_DEVICE else name, device_id)
            for name, device_id in devices
        ]
    return devices


# Voices that were renamed, so that saved settings keep working.
RENAMED_VOICES = {"Bixbi": "Lisa"}


def get_available_voices(sounds_dir):
    voices_dir = os.path.join(sounds_dir, "voices")
    if not os.path.isdir(voices_dir):
        return []
    return sorted(
        directory
        for directory in os.listdir(voices_dir)
        if os.path.isdir(os.path.join(voices_dir, directory))
    )


def resolve_voice(saved_voice, available_voices):
    """Return the voice to use when the saved one may no longer exist."""
    if saved_voice in available_voices or not available_voices:
        return saved_voice
    voice = RENAMED_VOICES.get(saved_voice)
    if voice in available_voices:
        return voice
    return "default" if "default" in available_voices else available_voices[0]


# Samples quieter than this (out of 32767) count as silence at the edges of a WAV.
SILENCE_THRESHOLD = 200
# How much of the silent edges to keep, so words neither clip nor run together.
LEADING_PAD_MS = 10
TRAILING_PAD_MS = 40
# Audio is fed in short chunks so that an interrupted announcement ends at once.
CHUNK_MS = 100


def trim_silence(data, channels, sample_rate, sample_width):
    """Return PCM data without the silence at its start and end."""
    if sample_width < 2:
        return data

    # Silence is measured on the top 16 bits of each little-endian sample.
    usable = len(data) - len(data) % (sample_width * channels)
    top = bytearray(usable // sample_width * 2)
    top[0::2] = data[sample_width - 2:usable:sample_width]
    top[1::2] = data[sample_width - 1:usable:sample_width]
    samples = array.array("h", bytes(top))

    block = max(1, sample_rate // 200) * channels

    def is_loud(start):
        part = samples[start:start + block]
        return max(part) > SILENCE_THRESHOLD or min(part) < -SILENCE_THRESHOLD

    starts = range(0, len(samples), block)
    first = next((start for start in starts if is_loud(start)), None)
    if first is None:
        return b""
    last = next(start for start in reversed(starts) if is_loud(start))

    begin = first // channels - sample_rate * LEADING_PAD_MS // 1000
    end = (last + block) // channels + sample_rate * TRAILING_PAD_MS // 1000
    frame_size = sample_width * channels
    return data[max(0, begin) * frame_size:min(usable, end * frame_size)]


class SoundWorker(threading.Thread):
    """Plays one announcement at a time; a new one replaces the current one."""

    def __init__(self, sounds_dir):
        super().__init__(name="SoundClockAudio", daemon=True)
        self.sounds_dir = sounds_dir
        self.queue = queue.Queue()
        self._state_lock = threading.RLock()
        self._generation = 0
        self._current_player = None
        # Only the worker thread uses these. Opening an audio stream is slow, so
        # one player per WAV format stays open between files and announcements.
        self._players = {}
        self._players_device = None
        self._clips = {}
        self.start()

    def play(self, sequence):
        """Interrupt whatever is playing and play this list of files."""
        self.stop_playback()
        if not sequence:
            return
        output_device = config.conf["soundClock"].get(
            "outputDevice",
            DEFAULT_OUTPUT_DEVICE,
        )
        with self._state_lock:
            self.queue.put((self._generation, list(sequence), output_device))

    def stop_playback(self):
        with self._state_lock:
            self._generation += 1
            player = self._current_player

        if player is not None:
            try:
                player.stop()
            except Exception:
                log.exception("SoundClock: Error stopping the active audio stream")

    def terminate(self):
        self.stop_playback()
        self.queue.put(None)
        if threading.current_thread() is not self:
            self.join(timeout=2.0)

    def _is_current(self, generation):
        with self._state_lock:
            return generation == self._generation

    def _load_clip(self, filename):
        """Return (format, audio data) for a WAV file, or None if unusable."""
        full_path = os.path.join(self.sounds_dir, filename)
        try:
            modified = os.path.getmtime(full_path)
        except OSError:
            log.debug("SoundClock: File not found, skipping: %s", full_path)
            return None

        cached = self._clips.get(full_path)
        if cached is not None and cached[0] == modified:
            return cached[1]

        try:
            with contextlib.closing(wave.open(full_path, "rb")) as wav_file:
                channels = wav_file.getnchannels()
                sample_rate = wav_file.getframerate()
                sample_width = wav_file.getsampwidth()
                data = wav_file.readframes(wav_file.getnframes())
            data = trim_silence(data, channels, sample_rate, sample_width)
        except Exception:
            log.exception("SoundClock: Could not read WAV file %s", full_path)
            return None

        clip = ((channels, sample_rate, sample_width * 8), data)
        self._clips[full_path] = (modified, clip)
        return clip

    def _get_player(self, audio_format, output_device):
        if output_device != self._players_device:
            self._players.clear()
            self._players_device = output_device

        player = self._players.get(audio_format)
        if player is None:
            channels, sample_rate, bits_per_sample = audio_format
            # If the selected device is missing, WavePlayer uses the default
            # device, and returns to the selected one when it is available again.
            player = nvwave.WavePlayer(
                channels=channels,
                samplesPerSec=sample_rate,
                bitsPerSample=bits_per_sample,
                outputDevice=output_device,
                wantDucking=False,
                purpose=nvwave.AudioPurpose.SOUNDS,
            )
            self._players[audio_format] = player
        return player

    def _play_segment(self, audio_format, data, output_device, generation):
        """Play data that shares one format. Blocks until finished or stopped."""
        player = self._get_player(audio_format, output_device)
        with self._state_lock:
            if generation != self._generation:
                return
            self._current_player = player

        try:
            channels, sample_rate, bits_per_sample = audio_format
            chunk_size = (
                max(1, sample_rate * CHUNK_MS // 1000)
                * channels
                * (bits_per_sample // 8)
            )
            for start in range(0, len(data), chunk_size):
                if not self._is_current(generation):
                    break
                player.feed(data[start:start + chunk_size])
            if self._is_current(generation):
                player.idle()
        finally:
            # Always needed: a stop request that arrives just before feed() does
            # not cancel that chunk. The stream stays open for the next use.
            player.stop()
            with self._state_lock:
                self._current_player = None

    def _play_sequence(self, sequence, output_device, generation):
        # Neighbouring files in the same format are joined, so they play as one
        # continuous stream with no gap between the words.
        segments = []
        for filename in sequence:
            clip = self._load_clip(filename)
            if clip is None or not clip[1]:
                continue
            audio_format, data = clip
            if segments and segments[-1][0] == audio_format:
                segments[-1][1].append(data)
            else:
                segments.append((audio_format, [data]))

        for audio_format, parts in segments:
            if not self._is_current(generation):
                return
            self._play_segment(
                audio_format, b"".join(parts), output_device, generation
            )

    def run(self):
        while True:
            item = self.queue.get()
            if item is None:
                break

            generation, sequence, output_device = item
            if not self._is_current(generation):
                continue
            try:
                self._play_sequence(sequence, output_device, generation)
            except Exception:
                log.exception("SoundClock: Error playing the announcement")
                # Start from freshly opened streams next time.
                self._players.clear()
        self._players.clear()


class SoundClockSettingsPanel(gui.SettingsPanel):
    title = "Sound Clock"
    worker = None

    def makeSettings(self, settingsSizer):
        sHelper = gui.guiHelper.BoxSizerHelper(self, orientation=wx.VERTICAL)

        intervals = [
            ("Off", 0),
            ("5 minutes", 5),
            ("15 minutes", 15),
            ("30 minutes", 30),
            ("1 hour", 60),
        ]
        self.intervalChoices = [item[0] for item in intervals]
        self.intervalValues = [item[1] for item in intervals]
        current_interval = config.conf["soundClock"]["interval"]
        try:
            interval_selection = self.intervalValues.index(current_interval)
        except ValueError:
            interval_selection = 0

        self.intervalList = sHelper.addLabeledControl(
            "Automatic announcement interval:",
            wx.Choice,
            choices=self.intervalChoices,
        )
        self.intervalList.SetSelection(interval_selection)

        formats = [
            ("12-hour format", "12h"),
            ("24-hour format", "24h"),
        ]
        self.formatChoices = [item[0] for item in formats]
        self.formatValues = [item[1] for item in formats]
        current_format = config.conf["soundClock"]["timeFormat"]
        try:
            format_selection = self.formatValues.index(current_format)
        except ValueError:
            format_selection = 0

        self.formatList = sHelper.addLabeledControl(
            "Time format:",
            wx.Choice,
            choices=self.formatChoices,
        )
        self.formatList.SetSelection(format_selection)

        base_dir = os.path.dirname(__file__)
        sounds_dir = os.path.join(base_dir, "sounds")
        chimes_dir = os.path.join(sounds_dir, "chimes")

        self.voiceChoices = get_available_voices(sounds_dir)
        current_voice = resolve_voice(
            config.conf["soundClock"]["voice"], self.voiceChoices
        )

        self.voiceList = sHelper.addLabeledControl(
            "Voice:",
            wx.Choice,
            choices=self.voiceChoices,
        )
        if self.voiceChoices:
            self.voiceList.SetStringSelection(current_voice)

        self.chimeChoices = []
        if os.path.isdir(chimes_dir):
            self.chimeChoices = sorted(
                filename
                for filename in os.listdir(chimes_dir)
                if filename.lower().endswith(".wav")
                and os.path.isfile(os.path.join(chimes_dir, filename))
            )
        if not self.chimeChoices:
            self.chimeChoices = ["No chimes found"]

        current_chime = config.conf["soundClock"]["chime"]
        if current_chime not in self.chimeChoices:
            current_chime = (
                "Chime.wav"
                if "Chime.wav" in self.chimeChoices
                else self.chimeChoices[0]
            )

        self.chimeList = sHelper.addLabeledControl(
            "Chime:",
            wx.Choice,
            choices=self.chimeChoices,
        )
        self.chimeList.SetStringSelection(current_chime)

        self.audioDevices = get_output_devices()
        self.audioDeviceNames = [name for name, _device_id in self.audioDevices]
        self.audioDeviceIds = [device_id for _name, device_id in self.audioDevices]
        saved_device_id = config.conf["soundClock"].get(
            "outputDevice",
            DEFAULT_OUTPUT_DEVICE,
        )

        if saved_device_id not in self.audioDeviceIds:
            self.audioDeviceNames.append(
                "Previously selected device (Unavailable)"
            )
            self.audioDeviceIds.append(saved_device_id)

        self.audioDeviceList = sHelper.addLabeledControl(
            "Audio Output Device:",
            wx.Choice,
            choices=self.audioDeviceNames,
        )
        self.audioDeviceList.SetSelection(
            self.audioDeviceIds.index(saved_device_id)
        )

        self.playVoiceCheckbox = sHelper.addItem(
            wx.CheckBox(self, label="Play Voice")
        )
        self.playVoiceCheckbox.SetValue(config.conf["soundClock"]["playVoice"])

        self.playChimeCheckbox = sHelper.addItem(
            wx.CheckBox(self, label="Play Chime")
        )
        self.playChimeCheckbox.SetValue(config.conf["soundClock"]["playChime"])

        self.autoCheckUpdatesCheckbox = sHelper.addItem(
            wx.CheckBox(
                self,
                label="Automatically check for updates when NVDA starts",
            )
        )
        self.autoCheckUpdatesCheckbox.SetValue(updater.isAutoCheckEnabled())

        self.checkForUpdatesButton = sHelper.addItem(
            wx.Button(self, label="Check for updates &now")
        )
        self.checkForUpdatesButton.Bind(wx.EVT_BUTTON, self.onCheckForUpdates)

    def onCheckForUpdates(self, evt):
        updater.checkForUpdates(manual=True)

    def onSave(self):
        config.conf["soundClock"]["interval"] = self.intervalValues[
            self.intervalList.GetSelection()
        ]
        config.conf["soundClock"]["timeFormat"] = self.formatValues[
            self.formatList.GetSelection()
        ]

        if self.voiceChoices:
            config.conf["soundClock"]["voice"] = self.voiceChoices[
                self.voiceList.GetSelection()
            ]

        if self.chimeChoices:
            selected_chime = self.chimeChoices[self.chimeList.GetSelection()]
            if selected_chime != "No chimes found":
                config.conf["soundClock"]["chime"] = selected_chime

        config.conf["soundClock"]["playVoice"] = self.playVoiceCheckbox.GetValue()
        config.conf["soundClock"]["playChime"] = self.playChimeCheckbox.GetValue()
        updater.setAutoCheckEnabled(self.autoCheckUpdatesCheckbox.GetValue())

        selected_device_id = self.audioDeviceIds[
            self.audioDeviceList.GetSelection()
        ]
        previous_device_id = config.conf["soundClock"].get(
            "outputDevice",
            DEFAULT_OUTPUT_DEVICE,
        )
        config.conf["soundClock"]["outputDevice"] = selected_device_id

        if (
            selected_device_id != previous_device_id
            and self.worker is not None
        ):
            self.worker.stop_playback()


class GlobalPlugin(globalPluginHandler.GlobalPlugin):
    def __init__(self):
        super().__init__()
        gui.NVDASettingsDialog.categoryClasses.append(SoundClockSettingsPanel)
        self.soundsDir = os.path.join(os.path.dirname(__file__), "sounds")
        self.worker = SoundWorker(self.soundsDir)
        SoundClockSettingsPanel.worker = self.worker
        self.lastAnnouncedTime = None

        self.timer = wx.Timer()
        self.timer.Bind(wx.EVT_TIMER, self.onTimer)
        self.timer.Start(5000)
        self.updateCheckTimer = updater.scheduleStartupCheck()

    def terminate(self):
        self.timer.Stop()
        if self.updateCheckTimer is not None:
            self.updateCheckTimer.Stop()
        self.worker.terminate()
        SoundClockSettingsPanel.worker = None
        try:
            gui.NVDASettingsDialog.categoryClasses.remove(SoundClockSettingsPanel)
        except ValueError:
            pass
        super().terminate()

    def onTimer(self, evt):
        interval = config.conf["soundClock"]["interval"]
        if interval == 0:
            return

        now = datetime.datetime.now()
        current_time = (now.day, now.hour, now.minute)
        if current_time != self.lastAnnouncedTime and now.minute % interval == 0:
            self.lastAnnouncedTime = current_time
            self.announceTime()

    def get_wav_sequence(self):
        now = datetime.datetime.now()
        time_format = config.conf["soundClock"]["timeFormat"]
        voice = resolve_voice(
            config.conf["soundClock"]["voice"],
            get_available_voices(self.soundsDir),
        )
        chime = config.conf["soundClock"]["chime"]
        play_chime = config.conf["soundClock"]["playChime"]
        play_voice = config.conf["soundClock"]["playVoice"]

        sequence = []
        if play_chime:
            sequence.append(os.path.join("chimes", chime))

        if play_voice:
            sequence.append(os.path.join("voices", voice, "Start.wav"))

            hour = now.hour
            minute = now.minute
            if time_format == "12h":
                display_hour = hour
                if display_hour == 0:
                    display_hour = 12
                elif display_hour > 12:
                    display_hour -= 12
                sequence.append(
                    os.path.join("voices", voice, f"{display_hour}.wav")
                )
            else:
                sequence.append(os.path.join("voices", voice, f"{hour}.wav"))

            if minute == 0:
                sequence.append(os.path.join("voices", voice, "00.wav"))
            elif minute < 10:
                sequence.append(os.path.join("voices", voice, "0.wav"))
                sequence.append(os.path.join("voices", voice, f"{minute}.wav"))
            else:
                sequence.append(os.path.join("voices", voice, f"{minute}.wav"))

            if time_format == "12h":
                suffix = "PM.wav" if hour >= 12 else "AM.wav"
                sequence.append(os.path.join("voices", voice, suffix))

        return sequence

    def announceTime(self):
        sequence = self.get_wav_sequence()
        log.info("SoundClock: Announcing time with sequence: %s", sequence)
        self.worker.play(sequence)

    @scriptHandler.script(
        description="Announces the current time using SoundClock.",
        gesture="kb:NVDA+alt+f12",
        category="Sound Clock",
    )
    def script_announceTime(self, gesture):
        self.announceTime()

    @scriptHandler.script(
        description="Checks for SoundClock add-on updates.",
        category="Sound Clock",
    )
    def script_checkForUpdates(self, gesture):
        updater.checkForUpdates(manual=True)

    @scriptHandler.script(
        description="Opens the Sound Clock settings panel.",
        gesture="kb:NVDA+alt+t",
        category="Sound Clock",
    )
    def script_openSettings(self, gesture):
        gui.mainFrame.prePopup()
        try:
            dialog = gui.NVDASettingsDialog(
                gui.mainFrame,
                initialCategory=SoundClockSettingsPanel,
            )
            dialog.Show()
        finally:
            gui.mainFrame.postPopup()
