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


class SoundWorker(threading.Thread):
    def __init__(self, sounds_dir):
        super().__init__(name="SoundClockAudio", daemon=True)
        self.sounds_dir = sounds_dir
        self.queue = queue.Queue()
        self._state_lock = threading.RLock()
        self._generation = 0
        self._current_player = None
        self.start()

    def play(self, sequence):
        if not sequence:
            return
        with self._state_lock:
            generation = self._generation
            output_device = config.conf["soundClock"].get(
                "outputDevice",
                DEFAULT_OUTPUT_DEVICE,
            )
            for filename in sequence:
                self.queue.put((generation, filename, output_device))

    def stop_playback(self):
        with self._state_lock:
            self._generation += 1
            player = self._current_player

        if player is not None:
            try:
                player.stop()
            except Exception:
                log.exception("SoundClock: Error stopping the active audio stream")

        while True:
            try:
                self.queue.get_nowait()
            except queue.Empty:
                break
            else:
                self.queue.task_done()

    def terminate(self):
        self.stop_playback()
        self.queue.put(None)
        if threading.current_thread() is not self:
            self.join(timeout=2.0)

    def _is_current(self, generation):
        with self._state_lock:
            return generation == self._generation

    def _resolve_output_device(self, requested_id):
        if requested_id == DEFAULT_OUTPUT_DEVICE:
            return DEFAULT_OUTPUT_DEVICE

        try:
            available_ids = {
                device.id for device in mmdevice.getOutputDevices()
            }
        except Exception:
            log.exception("SoundClock: Could not check whether the selected device is available")
            available_ids = set()

        if requested_id in available_ids:
            return requested_id

        log.warning(
            "SoundClock: Selected output device %r is unavailable; "
            "using System Default for this playback. The saved preference is retained.",
            requested_id,
        )
        return DEFAULT_OUTPUT_DEVICE

    def _play_file(self, full_path, requested_device, generation):
        player = None
        try:
            with contextlib.closing(wave.open(full_path, "rb")) as wav_file:
                if wav_file.getcomptype() != "NONE":
                    log.error(
                        "SoundClock: Unsupported WAV compression in %s",
                        full_path,
                    )
                    return

                channels = wav_file.getnchannels()
                sample_rate = wav_file.getframerate()
                bits_per_sample = wav_file.getsampwidth() * 8
                audio_data = wav_file.readframes(wav_file.getnframes())

            if not audio_data or not self._is_current(generation):
                return

            output_device = self._resolve_output_device(requested_device)
            try:
                player = nvwave.WavePlayer(
                    channels=channels,
                    samplesPerSec=sample_rate,
                    bitsPerSample=bits_per_sample,
                    outputDevice=output_device,
                    wantDucking=False,
                    purpose=nvwave.AudioPurpose.SOUNDS,
                )
            except OSError:
                if output_device == DEFAULT_OUTPUT_DEVICE:
                    raise
                log.exception(
                    "SoundClock: Could not open selected endpoint %r; "
                    "retrying this WAV through System Default",
                    output_device,
                )
                player = nvwave.WavePlayer(
                    channels=channels,
                    samplesPerSec=sample_rate,
                    bitsPerSample=bits_per_sample,
                    outputDevice=DEFAULT_OUTPUT_DEVICE,
                    wantDucking=False,
                    purpose=nvwave.AudioPurpose.SOUNDS,
                )

            if (
                output_device != DEFAULT_OUTPUT_DEVICE
                and output_device not in {
                    device.id for device in mmdevice.getOutputDevices()
                }
            ):
                player.close()
                player = None
                log.warning(
                    "SoundClock: Selected endpoint %r disappeared while opening; "
                    "explicitly retrying through System Default",
                    output_device,
                )
                player = nvwave.WavePlayer(
                    channels=channels,
                    samplesPerSec=sample_rate,
                    bitsPerSample=bits_per_sample,
                    outputDevice=DEFAULT_OUTPUT_DEVICE,
                    wantDucking=False,
                    purpose=nvwave.AudioPurpose.SOUNDS,
                )

            with self._state_lock:
                if generation != self._generation:
                    return
                self._current_player = player

            if not self._is_current(generation):
                player.stop()
                return

            player.feed(audio_data)
            if self._is_current(generation):
                player.idle()

        except Exception:
            log.exception("SoundClock: Error playing WAV file %s", full_path)
        finally:
            if player is not None:
                try:
                    player.close()
                except Exception:
                    log.exception("SoundClock: Error closing audio stream")
            with self._state_lock:
                if self._current_player is player:
                    self._current_player = None

    def run(self):
        while True:
            item = self.queue.get()
            if item is None:
                self.queue.task_done()
                break

            generation, filename, output_device = item
            try:
                if not self._is_current(generation):
                    continue

                full_path = os.path.join(self.sounds_dir, filename)
                if not os.path.isfile(full_path):
                    log.debug("SoundClock: File not found, skipping: %s", full_path)
                    continue

                self._play_file(full_path, output_device, generation)
            except Exception:
                log.exception("SoundClock: Unexpected playback worker error")
            finally:
                self.queue.task_done()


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
        voices_dir = os.path.join(sounds_dir, "voices")
        chimes_dir = os.path.join(sounds_dir, "chimes")

        self.voiceChoices = []
        if os.path.isdir(voices_dir):
            self.voiceChoices = [
                directory
                for directory in os.listdir(voices_dir)
                if os.path.isdir(os.path.join(voices_dir, directory))
            ]
        self.voiceChoices.sort()

        current_voice = config.conf["soundClock"]["voice"]
        if current_voice not in self.voiceChoices and self.voiceChoices:
            current_voice = (
                "default" if "default" in self.voiceChoices else self.voiceChoices[0]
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
        voice = config.conf["soundClock"]["voice"]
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
        self.worker.stop_playback()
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
