#!/usr/bin/env python3

import argparse
import html
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path


API_URL = "https://science.nasa.gov/wp-json/wp/v2/apod-basic"
FIRST_RANDOM_DATE = date(2000, 1, 1)
BATCH_DAYS = 25
PLACEHOLDER_IMAGES = {"nasa-logo@2x.png", "news-thumbnail.png"}
SCRIPT_DIR = Path(__file__).resolve().parent
MAX_DOWNLOAD_BYTES = 100 * 1024 * 1024
MAX_IMAGE_PIXELS = 100_000_000
MAGICK_LIMITS = [
    "-limit",
    "memory",
    "256MiB",
    "-limit",
    "map",
    "512MiB",
    "-limit",
    "disk",
    "1GiB",
    "-limit",
    "area",
    "100MP",
]
DISPLAY_SLOTS = {
    "Built-in Retina Display": 1,
    "Built-in Display": 1,
    "T24i-30": 2,
    "ASUS VP249": 3,
}


@dataclass(frozen=True)
class Config:
    daily_path: Path
    random_path: Path
    output_dir: Path
    max_attempts: int
    tolerance: float
    min_width: int
    min_height: int
    user_agent: str
    dataset_categories: Path


@dataclass(frozen=True)
class Monitor:
    name: str
    width: int
    height: int

    @property
    def size(self) -> str:
        return f"{self.width}x{self.height}"


@dataclass(frozen=True)
class Candidate:
    image_url: str
    width: int
    height: int


def load_env(path: Path) -> dict[str, str]:
    if not path.is_file():
        raise RuntimeError(f".env not found: {path}")
    values: dict[str, str] = {}
    for raw_line in path.read_text().splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip("'\"")
    return values


def positive_int(values: dict[str, str], name: str, default: int) -> int:
    try:
        value = int(values.get(name, str(default)))
    except ValueError as error:
        raise RuntimeError(f"Invalid {name}") from error
    if value <= 0:
        raise RuntimeError(f"Invalid {name}")
    return value


def load_config() -> Config:
    values = load_env(SCRIPT_DIR / ".env")
    daily_path = expand_path(values.get("DAILY_PATH", str(Path.home() / "Pictures/apod.jpg")))
    random_path = expand_path(values.get("RANDOM_PATH", str(Path.home() / "Pictures/randomapod.jpg")))
    return Config(
        daily_path=daily_path,
        random_path=random_path,
        output_dir=expand_path(values.get("OUTPUT_DIR", str(daily_path.parent))),
        max_attempts=positive_int(values, "MAX_ATTEMPTS", 20),
        tolerance=float(values.get("ASPECT_TOLERANCE_PERCENT", "10")),
        min_width=positive_int(values, "MIN_WIDTH", 100),
        min_height=positive_int(values, "MIN_HEIGHT", 100),
        user_agent=values.get("USER_AGENT", "apod-script/3.0"),
        dataset_categories=expand_path(
            values.get("DATASET_CATEGORIES", str(SCRIPT_DIR.parent / "APOD-Dataset/categories"))
        ),
    )


def expand_path(value: str) -> Path:
    return Path(os.path.expandvars(value)).expanduser()


def command_path(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise RuntimeError(f"Missing dependency: {name}")
    return path


def run(command: list[str], check: bool = True, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, check=check, text=True, capture_output=True, timeout=timeout)


def detect_monitors() -> list[Monitor]:
    script = """ObjC.import('AppKit');
var values = $.NSScreen.screens.js.map(function(screen) {
    var frame = screen.frame;
    return screen.localizedName.js + '\\t' + Math.round(frame.size.width) + '\\t' + Math.round(frame.size.height);
});
values.join('\\n');"""
    result = run([command_path("osascript"), "-l", "JavaScript", "-e", script], check=False, timeout=15)
    monitors: list[Monitor] = []
    for line in result.stdout.splitlines():
        fields = line.split("\t")
        if len(fields) != 3:
            continue
        try:
            monitors.append(Monitor(fields[0], int(fields[1]), int(fields[2])))
        except ValueError:
            continue
    if not monitors:
        raise RuntimeError("No displays detected")
    monitors.sort(key=lambda monitor: not is_builtin(monitor.name))
    return monitors


def is_builtin(name: str) -> bool:
    return "Built-in" in name or "Color LCD" in name


def request_json(config: Config, parameters: dict[str, str | int]) -> object:
    url = f"{API_URL}?{urllib.parse.urlencode(parameters)}"
    request = urllib.request.Request(url, headers={"User-Agent": config.user_agent})
    last_error: Exception | None = None
    for attempt in range(2):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.load(response)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as error:
            last_error = error
            if attempt == 0:
                time.sleep(1)
    raise RuntimeError(f"NASA request failed: {last_error}")


def download(url: str, destination: Path, config: Config) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": config.user_agent})
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.{time.time_ns()}.tmp")
    try:
        with urllib.request.urlopen(request, timeout=30) as response, temporary.open("wb") as output:
            content_length = response.headers.get("Content-Length")
            if content_length and content_length.isdigit() and int(content_length) > MAX_DOWNLOAD_BYTES:
                raise RuntimeError("Image exceeds 100 MB")
            downloaded = 0
            while chunk := response.read(1024 * 1024):
                downloaded += len(chunk)
                if downloaded > MAX_DOWNLOAD_BYTES:
                    raise RuntimeError("Image exceeds 100 MB")
                output.write(chunk)
        validate_image_signature(temporary)
        temporary.replace(destination)
        clear_quarantine(destination)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def validate_image_signature(path: Path) -> None:
    with path.open("rb") as image:
        header = image.read(16)
    supported = (
        header.startswith(b"\xff\xd8\xff")
        or header.startswith(b"\x89PNG\r\n\x1a\n")
        or header.startswith((b"GIF87a", b"GIF89a", b"BM", b"II*\x00", b"MM\x00*"))
        or (header.startswith(b"RIFF") and header[8:12] == b"WEBP")
    )
    if not supported:
        raise RuntimeError("Downloaded file is not a supported image")


def clear_quarantine(path: Path) -> None:
    subprocess.run(
        [command_path("xattr"), "-d", "com.apple.quarantine", str(path)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )


def identify_command() -> list[str]:
    magick = shutil.which("magick")
    if magick:
        return [magick, "identify", *MAGICK_LIMITS]
    identify = shutil.which("identify")
    if identify:
        return [identify, *MAGICK_LIMITS]
    raise RuntimeError("Missing dependency: ImageMagick")


def image_dimensions(path: Path, identify: list[str]) -> tuple[int, int]:
    validate_image_signature(path)
    result = run([*identify, "-format", "%w %h", f"{path}[0]"])
    width, height = result.stdout.split()[:2]
    dimensions = int(width), int(height)
    if dimensions[0] <= 0 or dimensions[1] <= 0 or dimensions[0] * dimensions[1] > MAX_IMAGE_PIXELS:
        raise RuntimeError("Image dimensions exceed the safety limit")
    return dimensions


def image_matches(path: Path, monitor: Monitor, config: Config, identify: list[str]) -> bool:
    difference = aspect_difference(path, monitor, config, identify)
    return difference is not None and difference <= config.tolerance


def aspect_difference(
    path: Path, monitor: Monitor, config: Config, identify: list[str]
) -> float | None:
    try:
        width, height = image_dimensions(path, identify)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return None
    return size_difference(width, height, monitor, config)


def size_difference(width: int, height: int, monitor: Monitor, config: Config) -> float | None:
    if width < config.min_width or height < config.min_height:
        return None
    if width * height > MAX_IMAGE_PIXELS:
        return None
    if (width >= height) != (monitor.width >= monitor.height):
        return None
    image_ratio = width / height
    monitor_ratio = monitor.width / monitor.height
    return abs(image_ratio / monitor_ratio - 1) * 100


def parse_candidate(item: object) -> Candidate | None:
    if not isinstance(item, dict) or not isinstance(item.get("hdurl"), str):
        return None
    image_url = html.unescape(item["hdurl"])
    if not valid_url(image_url):
        return None
    parsed = urllib.parse.urlparse(image_url)
    if parsed.path.rsplit("/", 1)[-1] in PLACEHOLDER_IMAGES:
        return None
    query = urllib.parse.parse_qs(parsed.query)
    if "w" not in query or "h" not in query:
        # NASA moved dimensions out of hdurl into basic_html's og:image meta tag.
        match = re.search(
            r'property="og:image"\s+content="([^"]+)"',
            str(item.get("basic_html") or ""),
        )
        if not match:
            return None
        og_parsed = urllib.parse.urlparse(html.unescape(match.group(1)))
        if og_parsed.path.rsplit("/", 1)[-1] in PLACEHOLDER_IMAGES:
            return None
        query = urllib.parse.parse_qs(og_parsed.query)
    try:
        width, height = int(query["w"][0]), int(query["h"][0])
    except (KeyError, ValueError):
        return None
    if width <= 0 or height <= 0:
        return None
    return Candidate(image_url, width, height)


def candidate_matches(candidate: Candidate, monitor: Monitor, config: Config) -> bool:
    difference = size_difference(candidate.width, candidate.height, monitor, config)
    return difference is not None and difference <= config.tolerance


def random_candidates(config: Config) -> list[Candidate]:
    span = (date.today() - FIRST_RANDOM_DATE).days - BATCH_DAYS
    start = FIRST_RANDOM_DATE + timedelta(days=random.randint(0, span))
    end = start + timedelta(days=BATCH_DAYS - 1)
    response = request_json(
        config,
        {"per_page": BATCH_DAYS, "date_from": f"{start:%y%m%d}", "date_to": f"{end:%y%m%d}"},
    )
    if not isinstance(response, list):
        raise RuntimeError("Unexpected NASA response")
    candidates = [candidate for item in response if (candidate := parse_candidate(item))]
    return sorted(candidates, key=lambda candidate: candidate.width * candidate.height, reverse=True)


def valid_url(value: object) -> bool:
    if not isinstance(value, str) or any(character.isspace() for character in value):
        return False
    return urllib.parse.urlparse(value).scheme in {"http", "https"}


def random_wallpaper(destination: Path, monitor: Monitor, config: Config, identify: list[str]) -> int:
    batch_failures = 0
    for attempt in range(1, config.max_attempts + 1):
        try:
            candidates = random_candidates(config)
        except RuntimeError:
            batch_failures += 1
            if batch_failures >= 5:
                break
            continue
        batch_failures = 0
        for candidate in candidates:
            if not candidate_matches(candidate, monitor, config):
                continue
            try:
                download(candidate.image_url, destination, config)
            except (OSError, RuntimeError, urllib.error.URLError, TimeoutError):
                continue
            if image_matches(destination, monitor, config, identify):
                return attempt
            destination.unlink(missing_ok=True)
    fallback_wallpaper(destination, monitor, config, identify)
    print(f"No online match found after {attempt} batches; used local dataset fallback")
    return attempt


def fallback_wallpaper(destination: Path, monitor: Monitor, config: Config, identify: list[str]) -> None:
    directory = config.dataset_categories / "crop-acceptable"
    if not directory.is_dir():
        raise RuntimeError(f"Dataset fallback category not found: {directory}")
    candidates = [path for path in directory.iterdir() if path.is_file() and not path.is_symlink()]
    random.shuffle(candidates)
    for candidate in candidates:
        try:
            width, height = image_dimensions(candidate, identify)
        except (OSError, RuntimeError, subprocess.SubprocessError, ValueError):
            continue
        if width < config.min_width or height < config.min_height:
            continue
        if (width >= height) != (monitor.width >= monitor.height):
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(candidate, destination)
        clear_quarantine(destination)
        return
    raise RuntimeError(f"No usable images found in dataset fallback category: {directory}")


def daily_candidate(config: Config) -> Candidate | None:
    try:
        response = request_json(config, {"per_page": 1})
    except RuntimeError:
        return None
    if not isinstance(response, list) or not response:
        return None
    return parse_candidate(response[0])


def acquire_wallpapers(
    config: Config,
    monitors: list[Monitor],
    identify: list[str],
    skipped: set[str],
    random_only: bool,
) -> tuple[list[Monitor], list[Path], int]:
    config.output_dir.mkdir(parents=True, exist_ok=True)
    completed_monitors: list[Monitor] = []
    wallpapers: list[Path] = []
    failures = 0
    today = None if random_only or monitors[0].name in skipped else daily_candidate(config)
    for index, monitor in enumerate(monitors):
        if monitor.name in skipped:
            print(f"Skipped {monitor.name} ({monitor.size})")
            continue
        try:
            if index == 0:
                destination = config.daily_path
                matched = False
                if today and candidate_matches(today, monitor, config):
                    try:
                        download(today.image_url, destination, config)
                        matched = image_matches(destination, monitor, config, identify)
                    except (OSError, RuntimeError, urllib.error.URLError, TimeoutError):
                        matched = False
                if not matched:
                    destination = config.random_path
                    random_wallpaper(destination, monitor, config, identify)
            else:
                destination = config.output_dir / f"apod-{index + 1}.jpg"
                random_wallpaper(destination, monitor, config, identify)
            completed_monitors.append(monitor)
            wallpapers.append(destination)
            print(f"{monitor.name} ({monitor.size}): {destination}")
        except RuntimeError as error:
            failures += 1
            print(error, file=sys.stderr)
    if not wallpapers and failures:
        raise RuntimeError("No wallpapers were created")
    return completed_monitors, wallpapers, failures


def apply_wallpapers(monitors: list[Monitor], wallpapers: list[Path]) -> int:
    cache = Path.home() / "Library/Caches/APOD-Script"
    cache.mkdir(parents=True, exist_ok=True)
    run_id = time.time_ns()
    failures = 0
    applied_count = 0
    for index, (monitor, wallpaper) in enumerate(zip(monitors, wallpapers, strict=True), start=1):
        cached = cache / f"{run_id}-{index}{wallpaper.suffix or '.jpg'}"
        shutil.copy(wallpaper, cached)
        clear_quarantine(cached)
        name_literal = json.dumps(monitor.name)
        path_literal = json.dumps(str(cached))
        script = f"""ObjC.import('AppKit');
var name = {name_literal};
var path = {path_literal};
var screens = $.NSScreen.screens.js.filter(function(screen) {{ return screen.localizedName.js === name; }});
if (screens.length !== 1) throw new Error('Display not found: ' + name);
var screen = screens[0];
var workspace = $.NSWorkspace.sharedWorkspace;
var url = $.NSURL.fileURLWithPath(path);
var options = $.NSMutableDictionary.dictionaryWithDictionary(workspace.desktopImageOptionsForScreen(screen));
options.setObjectForKey($.NSNumber.numberWithInteger($.NSImageScaleAxesIndependently), $.NSWorkspaceDesktopImageScalingKey);
options.setObjectForKey($.NSNumber.numberWithBool(false), $.NSWorkspaceDesktopImageAllowClippingKey);
var error = Ref();
var success = workspace.setDesktopImageURLForScreenOptionsError(url, screen, options, error);
if (!success) throw new Error(error[0] ? error[0].localizedDescription.js : 'Wallpaper update failed');
var appliedPath = workspace.desktopImageURLForScreen(screen).path.js;
if (appliedPath !== path) throw new Error('Wallpaper update was not retained for ' + name);"""
        applied = False
        last_error = "unknown error"
        for attempt in range(3):
            result = run(
                [command_path("osascript"), "-l", "JavaScript", "-e", script],
                check=False,
                timeout=15,
            )
            if result.returncode == 0:
                applied = True
                applied_count += 1
                break
            last_error = result.stderr.strip() or f"exit status {result.returncode}"
            if attempt < 2:
                time.sleep(1)
        if not applied:
            failures += 1
            print(f"Failed to apply wallpaper for {monitor.name}: {last_error}", file=sys.stderr)
    if applied_count:
        subprocess.run(
            [command_path("killall"), "WallpaperAgent"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    return failures


def git(*arguments: str, capture: bool = False) -> str:
    result = subprocess.run(
        [command_path("git"), "-C", str(SCRIPT_DIR), *arguments],
        check=True,
        text=True,
        capture_output=capture,
    )
    return result.stdout.strip() if capture else ""


def displayed_wallpapers() -> list[tuple[str, Path]]:
    script = """ObjC.import('AppKit');
var workspace = $.NSWorkspace.sharedWorkspace;
$.NSScreen.screens.js.map(function(screen) {
    var url = workspace.desktopImageURLForScreen(screen);
    return screen.localizedName.js + '\\t' + (url ? url.path.js : '');
}).join('\\n');"""
    result = run([command_path("osascript"), "-l", "JavaScript", "-e", script], timeout=15)
    displayed: list[tuple[str, Path]] = []
    for line in result.stdout.splitlines():
        name, separator, value = line.partition("\t")
        if separator and value:
            displayed.append((name, Path(value)))
    return displayed


def active_wallpapers(
    monitors: list[Monitor], displayed: list[tuple[str, Path]]
) -> dict[str, Path]:
    paths = dict(displayed)
    wallpapers: dict[str, Path] = {}
    for monitor in monitors:
        path = paths.get(monitor.name)
        if path is None or not path.is_file():
            raise RuntimeError(f"Active wallpaper not found for {monitor.name}")
        wallpapers[monitor.name] = path
    return wallpapers


def clean_cache(displayed: list[tuple[str, Path]]) -> None:
    cache = Path.home() / "Library/Caches/APOD-Script"
    preserved = {path.resolve() for _, path in displayed}
    cutoff = time.time() - 7 * 24 * 60 * 60
    for path in cache.glob("*.jpg"):
        if path.resolve() not in preserved and path.stat().st_mtime < cutoff:
            path.unlink()


def publish(wallpapers: dict[str, Path]) -> None:
    working_tree = git("status", "--porcelain", "--untracked-files=all", capture=True).splitlines()
    if working_tree:
        print("Wallpaper not published: repository has uncommitted changes", file=sys.stderr)
        return
    git("fetch", "origin", "main")
    unpublished = git("diff", "--name-only", "origin/main..HEAD", capture=True).splitlines()
    if any(path != "README.md" and not re.fullmatch(r"\d{3}\.jpg", path) for path in unpublished):
        raise RuntimeError("Local branch has unpushed commits")
    published: list[Path] = []
    for display, wallpaper in wallpapers.items():
        slot = DISPLAY_SLOTS.get(display)
        if slot is None:
            print(f"Wallpaper not published for {display}: no Git image slot configured", file=sys.stderr)
            continue
        image_dimensions(wallpaper, identify_command())
        destination = SCRIPT_DIR / f"{slot:03}.jpg"
        temporary = destination.with_name(f".{destination.name}.{time.time_ns()}.tmp.jpg")
        try:
            subprocess.run(
                [command_path("magick"), *MAGICK_LIMITS, f"{wallpaper}[0]", "-strip", str(temporary)],
                check=True,
                capture_output=True,
                timeout=60,
            )
            temporary.replace(destination)
        except (OSError, subprocess.SubprocessError):
            temporary.unlink(missing_ok=True)
            raise
        destination.chmod(0o644)
        published.append(destination)
    tracked = git("ls-files", capture=True).splitlines()
    numbered = {path for path in tracked if re.fullmatch(r"\d{3}\.jpg", path)}
    numbered.update(path.name for path in published)
    readme = SCRIPT_DIR / "README.md"
    content = readme.read_text()
    version = time.time_ns()
    images = "\n".join(
        f"![Wallpaper {slot}](https://raw.githubusercontent.com/yohanduartep/APOD-Script/refs/heads/main/{slot:03}.jpg?v={version})"
        for slot in sorted(set(DISPLAY_SLOTS.values()))
        if f"{slot:03}.jpg" in numbered
    )
    section = f"## Current wallpapers\n\n{images}\n\n"
    updated = re.sub(r"## Current wallpapers\n.*?(?=## )", section, content, flags=re.DOTALL)
    readme.write_text(updated)
    managed = ["README.md", *[path.name for path in published]]
    git("add", "--all", "--", *managed)
    changed = subprocess.run([command_path("git"), "-C", str(SCRIPT_DIR), "diff", "--cached", "--quiet"]).returncode
    if changed:
        git("commit", "-m", f"Update wallpapers {date.today().isoformat()}", "--", *managed)
        git("push", "origin", "HEAD:main")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--skip", action="append", default=[], metavar="DISPLAY")
    parser.add_argument("--random", action="store_true", help="skip today's APOD and use random images")
    return parser.parse_args()


def main() -> int:
    try:
        arguments = parse_args()
        config = load_config()
        monitors = detect_monitors()
        monitor_names = {monitor.name for monitor in monitors}
        unknown = set(arguments.skip) - monitor_names
        for display in sorted(unknown):
            print(f"Skip ignored; display not connected: {display}")
        identify = identify_command()
        completed_monitors, wallpapers, failures = acquire_wallpapers(
            config, monitors, identify, set(arguments.skip), arguments.random
        )
        application_failures = apply_wallpapers(completed_monitors, wallpapers)
        failures += application_failures
        displayed = displayed_wallpapers()
        active = active_wallpapers(completed_monitors, displayed)
        for monitor, wallpaper in zip(completed_monitors, wallpapers, strict=True):
            active[monitor.name] = wallpaper
        publish(active)
        clean_cache(displayed)
        print(f"Done: created {len(wallpapers)} monitor-matched wallpaper(s), {failures} failed")
        return 1 if failures else 0
    except (RuntimeError, OSError, subprocess.SubprocessError, urllib.error.URLError) as error:
        print(error, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
