"""Musique de fond libre de droits.

Si des pistes libres de droits sont déposées dans data/music/<genre>/ (mp3, wav,
ogg), l'une d'elles est choisie. Sinon, une nappe d'ambiance est synthétisée par
ffmpeg : créée par le programme lui-même, elle n'appartient à personne d'autre.
"""
from __future__ import annotations

import random
import subprocess
from pathlib import Path

from ..config import get_settings

PADS = {
    # accord mineur sourd qui respire lentement
    "mystere": ("0.16*sin(2*PI*110*t)*(0.55+0.45*sin(2*PI*0.07*t))"
                "+0.11*sin(2*PI*130.81*t)*(0.5+0.5*sin(2*PI*0.05*t+1))"
                "+0.09*sin(2*PI*164.81*t)*(0.5+0.5*sin(2*PI*0.09*t+2))"
                "+0.035*sin(2*PI*329.63*t)*(0.5+0.5*sin(2*PI*0.21*t))", 1400),
    # intervalles dissonants et souffle de vent
    "horreur": ("0.15*sin(2*PI*73.42*t)*(0.6+0.4*sin(2*PI*0.04*t))"
                "+0.10*sin(2*PI*77.78*t)*(0.5+0.5*sin(2*PI*0.06*t+1))"
                "+0.07*sin(2*PI*103.83*t)*(0.4+0.6*sin(2*PI*0.03*t+2))"
                "+0.05*(random(0)-0.5)*(0.5+0.5*sin(2*PI*0.08*t))", 900),
    # accord majeur doux
    "romance": ("0.12*sin(2*PI*130.81*t)*(0.6+0.4*sin(2*PI*0.06*t))"
                "+0.10*sin(2*PI*164.81*t)*(0.5+0.5*sin(2*PI*0.08*t+1))"
                "+0.09*sin(2*PI*196.00*t)*(0.5+0.5*sin(2*PI*0.05*t+2))"
                "+0.05*sin(2*PI*261.63*t)*(0.5+0.5*sin(2*PI*0.12*t+3))", 2200),
}


def library_track(genre: str) -> Path | None:
    folder = Path(get_settings().data_dir) / "music" / genre
    if not folder.is_dir():
        return None
    tracks = [p for p in folder.iterdir() if p.suffix.lower() in (".mp3", ".wav", ".ogg", ".m4a")]
    return random.choice(tracks) if tracks else None


def make_music(genre: str, seconds: float, out: Path) -> None:
    fade_out = max(0.5, seconds - 2.0)
    track = library_track(genre)
    if track:
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-stream_loop", "-1", "-i", str(track),
               "-t", f"{seconds:.2f}", "-af",
               f"aresample=44100,aformat=channel_layouts=mono,afade=t=in:st=0:d=1.5,afade=t=out:st={fade_out:.2f}:d=2",
               str(out)]
    else:
        expr, cutoff = PADS.get(genre, PADS["mystere"])
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
               f"aevalsrc='{expr}':s=44100:d={seconds:.2f}",
               "-af", (f"lowpass=f={cutoff},aecho=0.8:0.6:140|280:0.22|0.12,"
                       f"afade=t=in:st=0:d=1.5,afade=t=out:st={fade_out:.2f}:d=2"),
               "-ac", "1", str(out)]
    subprocess.run(cmd, check=True, capture_output=True)
