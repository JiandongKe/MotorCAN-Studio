"""Windows simulator performance and unattended soak runner. No physical CAN."""
import argparse
import ctypes
import json
import tempfile
from ctypes import wintypes
from pathlib import Path
from time import monotonic, process_time
from PySide6.QtCore import QSettings, QTimer
from PySide6.QtWidgets import QApplication
from motorcan.window import MainWindow

class Memory(ctypes.Structure):
    _fields_ = [('cb', wintypes.DWORD), ('faults', wintypes.DWORD)] + [
        (name, ctypes.c_size_t) for name in ('peak_ws', 'ws', 'peak_pool_paged', 'pool_paged',
             'peak_pool_nonpaged', 'pool_nonpaged', 'pagefile', 'peak_pagefile', 'private')]

def memory():
    info = Memory()
    info.cb = ctypes.sizeof(info)
    api = ctypes.windll.kernel32
    api.GetCurrentProcess.restype = wintypes.HANDLE
    api.K32GetProcessMemoryInfo.argtypes = (wintypes.HANDLE, ctypes.POINTER(Memory), wintypes.DWORD)
    if not api.K32GetProcessMemoryInfo(api.GetCurrentProcess(), ctypes.byref(info), info.cb):
        raise OSError("K32GetProcessMemoryInfo")
    return round(info.ws/2**20, 2), round(info.private/2**20, 2)

p=argparse.ArgumentParser()
for key in ('count','rate','seconds'):
    p.add_argument(key,type=int)
p.add_argument("--record", action="store_true")
p.add_argument("--gaps", action="store_true")
args = p.parse_args()
app = QApplication([])
app.setStyle("Fusion")
with tempfile.TemporaryDirectory() as tmp:
    base = Path(tmp)
    settings = QSettings(str(base/'review.ini'),QSettings.Format.IniFormat)
    settings.setValue("sim/channel_count", args.count)
    window = MainWindow(settings)
    assert window.mode == 'sim'
    window.wave.window.setCurrentIndex(4)
    # Match nominal frame load despite using 3 channels per frame.
    groups = (args.count + 2) // 3
    requested = args.rate * ((args.count + 3) // 4)
    window.simulated_rate = requested / groups
    if args.gaps:
        from motorcan.transport import Simulator
        from motorcan.wire import WAVE_IDS
        class DropFrames(Simulator):
            def recv(self, timeout):
                frame = super().recv(timeout)
                if frame and frame.can_id == WAVE_IDS[1] and self.frame_number % 97 == 2:
                    frame = super().recv(timeout)
                return frame
        import motorcan.session
        motorcan.session.Simulator = DropFrames
    window.show()
    window.toggle_connection()
    timer = QTimer()
    tick = 0
    start = prev = monotonic()
    cpu_start = process_time()
    mark = 0
    recording_started = False
    worst = 0
    event_max = command_max = 0
    def sample():
        global prev, mark, worst, event_max, command_max, recording_started
        now = monotonic()
        dur = now-start
        worst = max(worst, (now-prev)*1000)
        prev = now
        session = window.session
        if not window.wave.capturing and window.wave.capture.isEnabled():
            window.wave.capture.click()
        if args.record and window.online and not recording_started:
            recording_started = True
            window._record("wave", True)
        event_max = max(event_max, session.events.qsize())
        command_max = max(command_max, session.commands.qsize())
        if dur>=mark or dur>=args.seconds:
            rx, tx, errors, _, _, _ = session.snapshot()
            working, private = memory()
            groups = (args.count+2)//3
            draws = window.wave.count
            ring_lengths = [item.size for item in session.samples.snapshot(keys=[window.signals[0].id]).values()]
            print(json.dumps(dict(t=round(dur,3), requested_channels=args.count, desired_rate=requested, new_protocol_groups=groups,
                target_fps=60, rx=rx, wave_frames=session.transport.frame_number if hasattr(session,'transport') else 0,
                tx=tx, errors=errors, ui_fps=round(draws/dur,3), cpu_s=round(process_time()-cpu_start,3),
                ws_mib=working, private_mib=private, max_gap_ms=round(worst,2), events=event_max,
                commands=command_max, raw_history=len(session.recent_frames()), ring=ring_lengths[0],
                missing=session.wave_sequence.stats["missing_frames"],
                recorder_queue=session.recorders["wave"].queue.qsize() if "wave" in session.recorders else 0,
                plotted=sum(curve.xData is not None and len(curve.xData)>0 for curve in window.wave.curves.values()))),flush=True)
            mark += 10
        if dur>=args.seconds:
            timer.stop()
            QTimer.singleShot(0,window.close)
    timer.timeout.connect(sample)
    timer.start(50)
    app.exec()
