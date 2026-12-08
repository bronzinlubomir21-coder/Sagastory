"""Montage de la vidéo verticale avec ffmpeg.

Chaque scène devient un plan animé (zoom ou panoramique lent sur l'image), calé
sur la durée de sa voix. Viennent ensuite la musique, les sous-titres, la
mention « Généré par IA » (visible pendant toute la vidéo), le filigrane des
forfaits qui en ont un, et le carton « À suivre… » à la fin.
"""
from __future__ import annotations

import math
import os
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from PIL import Image

from ..plans import Tier
from .images import fit_cover
from .music import make_music

FPS = 30          # images par seconde par défaut (une formule peut en avoir plus : tier.fps)
LEAD = 0.15       # petit silence avant la voix de chaque scène
TAIL = 0.30       # respiration après chaque scène
END_CARD = 2.2    # durée du carton « À suivre… »
TITLE_END = 2.8   # le titre reste affiché jusqu'à ce moment
MAX_TEMPO = 1.3   # accélération maximale de la voix si le texte est trop long
FONT = "Noto Sans"
NO_SPACE_LANGS = {"ja", "zh", "th"}
MOTIONS = ("in", "up", "out", "right", "down", "left")
ACCENT = {"mystere": "&H0039B4F5", "horreur": "&H004848E0", "romance": "&H00B18FFF"}


class RenderError(Exception):
    pass


@dataclass
class RenderScene:
    image: Path | None
    audio: Path
    text: str
    video: Path | None = None  # plan filmé par l'IA (vraie vidéo IA : pas d'image du tout)
    sound: Path | None = None  # bruitage d'ambiance sous la voix (facultatif)


@dataclass
class Timing:
    tempo: float
    frames: list[int]
    speech: list[float]
    fps: int = FPS

    @property
    def starts(self) -> list[float]:
        out, t = [], 0
        for f in self.frames:
            out.append(t / self.fps)
            t += f
        return out

    @property
    def total(self) -> float:
        return sum(self.frames) / self.fps


@dataclass
class RenderResult:
    duration: float
    size: int


def run(cmd: list[str], cwd: Path | None = None) -> None:
    proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RenderError(f"ffmpeg a échoué : {proc.stderr.strip()[-800:]}")


def probe_duration(path: Path) -> float:
    proc = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                           "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
                          capture_output=True, text=True)
    try:
        return float(proc.stdout.strip())
    except ValueError as exc:
        raise RenderError(f"Durée illisible : {path.name}") from exc


# --- Calcul des durées -------------------------------------------------------------

def plan_timing(durations: list[float], max_seconds: float, fps: int = FPS) -> Timing:
    """Durée de chaque plan (en images) ; la voix est légèrement accélérée si le total dépasse."""
    n = len(durations)
    fixed = n * (LEAD + TAIL) + END_CARD
    budget = max_seconds - 0.3
    spoken = sum(durations)
    tempo = 1.0
    if spoken + fixed > budget:
        tempo = min(MAX_TEMPO, spoken / max(1.0, budget - fixed))
    speech = [d / tempo for d in durations]
    frames = []
    for i, s in enumerate(speech):
        seconds = LEAD + s + TAIL + (END_CARD if i == n - 1 else 0.0)
        frames.append(max(fps // 2, math.ceil(seconds * fps)))
    return Timing(tempo, frames, speech, fps)


# --- Voix off ---------------------------------------------------------------------

def build_narration(scenes: list[RenderScene], timing: Timing, work: Path) -> Path:
    inputs: list[str] = []
    parts: list[str] = []
    for i, sc in enumerate(scenes):
        inputs += ["-i", str(sc.audio)]
        seg = timing.frames[i] / timing.fps
        chain = f"[{i}:a]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=mono"
        if timing.tempo > 1.001:
            chain += f",atempo={timing.tempo:.4f}"
        chain += (f",adelay={int(LEAD * 1000)},apad=whole_dur={seg:.4f},"
                  f"atrim=0:{seg:.4f},asetpts=N/SR/TB[a{i}]")
        parts.append(chain)
    labels = "".join(f"[a{i}]" for i in range(len(scenes)))
    parts.append(f"{labels}concat=n={len(scenes)}:v=0:a=1[cat]")
    parts.append("[cat]loudnorm=I=-16:TP=-1.5:LRA=11,aresample=44100[out]")
    out = work / "narration.wav"
    run(["ffmpeg", "-y", "-loglevel", "error", *inputs, "-filter_complex", ";".join(parts),
         "-map", "[out]", "-ac", "1", str(out)])
    return out


# --- Bruitages d'ambiance ---------------------------------------------------------

def build_effects(scenes: list[RenderScene], timing: Timing, work: Path) -> Path | None:
    """Piste des bruitages : chacun joue sous sa scène, plus bas que la voix, avec un fondu."""
    items = [(i, sc.sound) for i, sc in enumerate(scenes) if sc.sound is not None and sc.sound.is_file()]
    if not items:
        return None
    total, starts = timing.total, timing.starts
    inputs: list[str] = []
    parts: list[str] = []
    for k, (i, path) in enumerate(items):
        inputs += ["-i", str(path)]
        seg = max(0.5, timing.frames[i] / timing.fps - (END_CARD if i == len(scenes) - 1 else 0.0))
        fade = min(0.6, seg / 4)
        parts.append(f"[{k}:a]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=mono,"
                     f"loudnorm=I=-25:TP=-3:LRA=11,aresample=44100,"
                     f"apad=whole_dur={seg:.3f},atrim=0:{seg:.3f},asetpts=N/SR/TB,"
                     f"afade=t=in:st=0:d=0.25,afade=t=out:st={seg - fade:.3f}:d={fade:.3f},"
                     f"adelay={int(starts[i] * 1000)},apad=whole_dur={total:.3f}[e{k}]")
    labels = "".join(f"[e{k}]" for k in range(len(items)))
    if len(items) == 1:
        parts.append(f"{labels}anull[out]")
    else:
        parts.append(f"{labels}amix=inputs={len(items)}:duration=longest:normalize=0[out]")
    out = work / "effects.wav"
    run(["ffmpeg", "-y", "-loglevel", "error", *inputs, "-filter_complex", ";".join(parts),
         "-map", "[out]", "-ac", "1", "-t", f"{total:.3f}", str(out)])
    return out


# --- Images animées ----------------------------------------------------------------

def motion(kind: str, frames: int) -> tuple[str, str, str]:
    """Expressions zoompan (zoom, x, y) pour un mouvement doux (accéléré puis freiné)."""
    p = f"(0.5-0.5*cos(PI*on/{max(1, frames - 1)}))"
    cx, cy = "iw/2-(iw/zoom/2)", "ih/2-(ih/zoom/2)"
    if kind == "in":
        return f"1+0.12*{p}", cx, cy
    if kind == "out":
        return f"1.12-0.12*{p}", cx, cy
    if kind == "up":
        return "1.12", cx, f"(ih-ih/zoom)*(1-{p})"
    if kind == "down":
        return "1.12", cx, f"(ih-ih/zoom)*{p}"
    if kind == "right":
        return "1.15", f"(iw-iw/zoom)*{p}", cy
    return "1.15", f"(iw-iw/zoom)*(1-{p})", cy


def render_clip(index: int, image: Path, frames: int, tier: Tier, work: Path) -> Path:
    w, h = tier.frame
    z, x, y = motion(MOTIONS[index % len(MOTIONS)], frames)
    # L'image est d'abord agrandie deux fois : le mouvement est plus fluide.
    vf = (f"scale={w * 2}:{h * 2}:flags=lanczos,"
          f"zoompan=z='{z}':x='{x}':y='{y}':d={frames}:s={w}x{h}:fps={tier.fps},"
          f"setsar=1,format=yuv420p")
    out = work / f"clip_{index:03d}.mp4"
    run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(image), "-vf", vf,
         "-frames:v", str(frames), "-c:v", "libx264", "-preset", "veryfast", "-crf", "17",
         "-r", str(tier.fps), "-an", str(out)])
    return out


def render_video_clip(index: int, video: Path, frames: int, tier: Tier, work: Path) -> Path:
    """Plan filmé par l'IA, recadré au format de la vidéo et calé sur la durée de la scène.

    Trop court : il est un peu ralenti (au plus x1,3), puis sa dernière image reste affichée."""
    w, h = tier.frame
    need = frames / tier.fps
    have = max(0.5, probe_duration(video))
    slow = min(1.3, max(1.0, need / have))
    vf = (f"scale={w}:{h}:force_original_aspect_ratio=increase:flags=lanczos,crop={w}:{h},"
          f"setpts={slow:.4f}*PTS,fps={tier.fps},tpad=stop_mode=clone:stop_duration={need + 1:.2f},"
          f"setsar=1,format=yuv420p")
    out = work / f"clip_{index:03d}.mp4"
    run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(video), "-vf", vf,
         "-frames:v", str(frames), "-c:v", "libx264", "-preset", "veryfast", "-crf", "17",
         "-r", str(tier.fps), "-an", str(out)])
    return out


def _clip(index: int, scene: RenderScene, frames: int, tier: Tier, work: Path) -> Path:
    if scene.video is not None:
        return render_video_clip(index, scene.video, frames, tier, work)
    if scene.image is None:
        raise RenderError(f"Scène {index + 1} sans image ni plan vidéo.")
    return render_clip(index, scene.image, frames, tier, work)


def render_clips(scenes: list[RenderScene], timing: Timing, tier: Tier, work: Path,
                 on_progress: Callable[[float], None] | None = None) -> list[Path]:
    workers = max(1, min(2, os.cpu_count() or 1))
    clips: list[Path | None] = [None] * len(scenes)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(_clip, i, sc, timing.frames[i], tier, work): i
                   for i, sc in enumerate(scenes)}
        done = 0
        for fut in futures:
            clips[futures[fut]] = fut.result()
            done += 1
            if on_progress:
                on_progress(done / len(scenes))
    return [c for c in clips if c is not None]


def concat_clips(clips: list[Path], work: Path) -> Path:
    listing = work / "clips.txt"
    listing.write_text("".join(f"file '{c.name}'\n" for c in clips), encoding="utf-8")
    out = work / "video.mp4"
    run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", listing.name,
         "-c", "copy", out.name], cwd=work)
    return out


# --- Sous-titres et mentions (format ASS) ------------------------------------------

def ass_escape(text: str) -> str:
    text = text.replace("\\", "/").replace("{", "(").replace("}", ")")
    return " ".join(text.split())


def ass_time(t: float) -> str:
    cs = max(0, int(round(t * 100)))
    h, rem = divmod(cs, 360000)
    m, rem = divmod(rem, 6000)
    s, cs = divmod(rem, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def caption_chunks(text: str, lang: str) -> list[str]:
    """Découpe la narration en sous-titres courts (5 mots au plus)."""
    text = " ".join(text.split())
    if not text:
        return []
    if lang in NO_SPACE_LANGS:
        out = []
        for piece in re.split(r"(?<=[。！？、，,.!?…])", text):
            piece = piece.strip()
            while len(piece) > 14:
                out.append(piece[:12])
                piece = piece[12:]
            if piece:
                out.append(piece)
        return out
    chunks, cur = [], []
    for word in text.split(" "):
        cur.append(word)
        end = word[-1:]
        if len(cur) >= 5 or end in ".!?…;:" or (end == "," and len(cur) >= 3):
            chunks.append(" ".join(cur))
            cur = []
    if cur:
        if chunks and len(cur) == 1 and len(chunks[-1].split(" ")) < 5:
            chunks[-1] += " " + cur[0]
        else:
            chunks.append(" ".join(cur))
    return chunks


def build_ass(*, scenes: list[RenderScene], timing: Timing, tier: Tier, genre: str, language: str,
              labels: dict, watermark: bool, story_title: str, episode_title: str,
              episode_no: int) -> str:
    w, h = tier.width, tier.height
    accent = ACCENT.get(genre, ACCENT["mystere"])
    cap = round(w * 0.068)
    small = round(w * 0.03)
    title = round(w * 0.082)
    end_size = round(w * 0.1)
    out = round(max(3, w * 0.0065))
    side = round(w * 0.09)
    top = round(h * 0.085)
    styles = [
        f"Style: Caption,{FONT},{cap},&H00FFFFFF,&H00FFFFFF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,"
        f"{out},2,2,{side},{side},{round(h * 0.27)},1",
        f"Style: Label,{FONT},{small},&H20FFFFFF,&H20FFFFFF,&H50000000,&H00000000,-1,0,0,0,100,100,0,0,1,"
        f"2,0,7,{round(w * 0.045)},{round(w * 0.045)},{top},1",
        f"Style: Mark,{FONT},{small},&H30FFFFFF,&H30FFFFFF,&H50000000,&H00000000,-1,0,0,0,100,100,0,0,1,"
        f"2,0,9,{round(w * 0.045)},{round(w * 0.045)},{top},1",
        f"Style: Title,{FONT},{title},&H00FFFFFF,&H00FFFFFF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,"
        f"{out + 1},3,8,{side},{side},{round(h * 0.2)},1",
        f"Style: End,{FONT},{end_size},{accent},{accent},&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,"
        f"{out + 1},3,5,{side},{side},0,1",
        f"Style: Shade,{FONT},10,&H00000000,&H00000000,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,"
        "0,0,7,0,0,0,1",
    ]
    total = timing.total
    events: list[str] = []

    def ev(layer: int, start: float, end: float, style: str, text: str) -> None:
        events.append(f"Dialogue: {layer},{ass_time(start)},{ass_time(end)},{style},,0,0,0,,{text}")

    ai_label = ass_escape(labels.get("ai_generated") or "AI-generated")
    ev(3, 0, total, "Label", ai_label)
    if watermark:
        ev(3, 0, total, "Mark", ass_escape(labels.get("made_with") or "Made with SagaStory"))

    starts = timing.starts
    first_end = starts[1] if len(starts) > 1 else total
    head = ass_escape(story_title)
    sub = ass_escape(episode_title)
    if episode_no > 0:
        line2 = f"#{episode_no} · {sub}" if sub else f"#{episode_no}"
    else:
        line2 = sub  # vidéo seule : pas de numéro d'épisode
    if head and line2:
        title_text = f"{{\\fad(250,350)}}{head}\\N{{\\fs{round(title * 0.6)}\\c{accent}&}}{line2}"
    elif head:
        title_text = f"{{\\fad(250,350)}}{head}"
    else:
        title_text = f"{{\\fad(250,350)\\c{accent}&}}{line2}"
    if head or line2:
        ev(2, 0.2, min(TITLE_END, first_end), "Title", title_text)

    for i, sc in enumerate(scenes):
        chunks = caption_chunks(sc.text, language)
        if not chunks:
            continue
        begin = starts[i] + LEAD
        speech = timing.speech[i]
        weights = [len(c) + 3 for c in chunks]
        unit = speech / sum(weights)
        t = begin
        for j, chunk in enumerate(chunks):
            dur = weights[j] * unit
            end = t + dur + (0.12 if j == len(chunks) - 1 else 0)
            ev(1, t, max(t + 0.25, end), "Caption",
               f"{{\\fad(60,0)\\fscx92\\fscy92\\t(0,100,\\fscx100\\fscy100)}}{ass_escape(chunk)}")
            t += dur

    end_start = starts[-1] + LEAD + timing.speech[-1] + 0.1
    shade = f"{{\\an7\\pos(0,0)\\p1\\bord0\\shad0\\1c&H000000&\\1a&H58&\\fad(400,0)}}m 0 0 l {w} 0 {w} {h} 0 {h}{{\\p0}}"
    ev(0, end_start, total, "Shade", shade)
    ev(4, end_start + 0.15, total, "End",
       f"{{\\fad(300,0)\\fscx85\\fscy85\\t(0,350,\\fscx100\\fscy100)}}"
       f"{ass_escape(labels.get('to_be_continued') or 'To be continued…')}")

    header = ("[Script Info]\nScriptType: v4.00+\nWrapStyle: 0\nScaledBorderAndShadow: yes\n"
              f"PlayResX: {w}\nPlayResY: {h}\nYCbCr Matrix: TV.709\n\n[V4+ Styles]\n"
              "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
              "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
              "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n")
    return (header + "\n".join(styles) + "\n\n[Events]\n"
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
            + "\n".join(events) + "\n")


# --- Assemblage final --------------------------------------------------------------

def final_mux(video: Path, narration: Path, music: Path, out: Path, total: float,
              metadata: dict[str, str], work: Path, effects: Path | None = None,
              size: tuple[int, int] | None = None, fps: int = FPS) -> None:
    """size : taille finale si elle dépasse celle des plans (2K, 4K) ; les sous-titres sont écrits
    après l'agrandissement, donc nets."""
    if effects is not None:
        mix = "[1:a][m][3:a]amix=inputs=3:duration=first:dropout_transition=0:normalize=0,"
    else:
        mix = "[1:a][m]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
    upscale = f"scale={size[0]}:{size[1]}:flags=lanczos," if size else ""
    graph = (f"[0:v]{upscale}ass=subs.ass,fade=t=in:st=0:d=0.35[v];"
             "[2:a]volume=0.14[m];"
             + mix + "aformat=sample_rates=44100:channel_layouts=stereo[a]")
    extra = ["-i", effects.name] if effects is not None else []
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", video.name, "-i", narration.name,
           "-i", music.name, *extra, "-filter_complex", graph, "-map", "[v]", "-map", "[a]",
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-profile:v", "high",
           "-pix_fmt", "yuv420p", "-r", str(fps), "-c:a", "aac", "-b:a", "160k",
           "-t", f"{total:.3f}", "-movflags", "+faststart+use_metadata_tags"]
    for key, value in metadata.items():
        cmd += ["-metadata", f"{key}={value}"]
    cmd.append(str(out))
    run(cmd, cwd=work)


def make_thumbnail(image: Path, out: Path) -> None:
    with Image.open(image) as img:
        fit_cover(img, 360, 640).save(out, "JPEG", quality=85)


def thumbnail_from_video(video: Path, out: Path, work: Path) -> None:
    """Miniature tirée d'un plan filmé (vers la première seconde)."""
    frame = work / "thumb_frame.png"
    at = min(1.0, max(0.0, probe_duration(video) / 3))
    run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{at:.2f}", "-i", str(video), "-frames:v", "1", str(frame)])
    make_thumbnail(frame, out)


def render(*, scenes: list[RenderScene], tier: Tier, genre: str, language: str, labels: dict,
           watermark: bool, story_title: str, episode_title: str, episode_no: int, work: Path,
           out: Path, thumb: Path, metadata: dict[str, str],
           on_progress: Callable[[float], None] | None = None) -> RenderResult:
    if not scenes:
        raise RenderError("Aucune scène à monter.")
    durations = [probe_duration(sc.audio) for sc in scenes]
    timing = plan_timing(durations, tier.max_seconds, tier.fps)
    narration = build_narration(scenes, timing, work)
    effects = build_effects(scenes, timing, work)
    music = work / "music.wav"
    make_music(genre, timing.total + 0.5, music)
    clips = render_clips(scenes, timing, tier, work,
                         (lambda f: on_progress(0.8 * f)) if on_progress else None)
    video = concat_clips(clips, work)
    (work / "subs.ass").write_text(build_ass(
        scenes=scenes, timing=timing, tier=tier, genre=genre, language=language, labels=labels,
        watermark=watermark, story_title=story_title, episode_title=episode_title,
        episode_no=episode_no), encoding="utf-8")
    final = (tier.width, tier.height)
    final_mux(video, narration, music, out, timing.total, metadata, work, effects,
              size=final if final != tier.frame else None, fps=tier.fps)
    if on_progress:
        on_progress(1.0)
    if scenes[0].image is not None:
        make_thumbnail(scenes[0].image, thumb)
    else:
        thumbnail_from_video(scenes[0].video, thumb, work)
    return RenderResult(duration=probe_duration(out), size=out.stat().st_size)
